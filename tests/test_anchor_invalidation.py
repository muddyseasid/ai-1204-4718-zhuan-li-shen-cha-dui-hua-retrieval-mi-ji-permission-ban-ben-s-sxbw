"""Acceptance tests for dialogue anchor invalidation after ACL downgrade and edition withdrawal.

Covers the rule set:
* multi-turn follow-ups inherit patent/version anchors from dialogue history;
* after revocation/downgrading or withdrawal, stale anchors must not leak into the rewritten
  query or retrieval prompt, and neighboring patents must never substitute for them;
* a turn that still locks onto a viewable current object is answered with exact source offsets;
* otherwise the examiner is asked to supply a case number and an empty-citation refusal is
  returned;
* every discarded anchor is persisted in the anchor dismissal ledger with live ACL/version state.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from patent_rag_vault.core.vault_db import VaultDB
from patent_rag_vault.rag_tribunal import (
    RagTribunalService,
    TribunalQueryRequest,
)
from patent_rag_vault.turn_rewriter import DialogueTurn, RewriteRequest, TurnRewriterService

BASELINE_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "patent_corpus_baseline.json"
POLICY_PATH = Path(__file__).resolve().parents[1] / "configs" / "vault_policy.json"
AS_OF = "2025-08-15T12:00:00Z"


class TestAnchorInvalidationAcceptance(unittest.TestCase):
    """End-to-end acceptance tests for stale/downgraded dialogue anchor handling."""

    def setUp(self) -> None:
        self.db = VaultDB(":memory:")
        self.db.seed_from_baseline_file(BASELINE_PATH)
        self.tribunal = RagTribunalService.from_vault_and_policy(
            vault_db=self.db,
            policy_path=POLICY_PATH,
        )

    def tearDown(self) -> None:
        self.db.close()

    def _followup_on_1542(self, turn_index: int = 2) -> TribunalQueryRequest:
        return TribunalQueryRequest(
            session_id="ANCHOR-1542",
            examiner_id="EXM-CHEM-01",
            as_of=AS_OF,
            history=(
                DialogueTurn("examiner", "请核查专利CN202410154290.8的硫化物固态电解质Li5.8PS方案。"),
                DialogueTurn("assistant", "已定位PAT-CN2024101542-REV1相关权利要求。"),
            ),
            current_query="该电解质在湿度15%环境下暴露30分钟后的H2S释放量是多少？",
            turn_index=turn_index,
        )

    def test_rewriter_surfaces_historical_anchor_without_injecting_into_query(self) -> None:
        """M2 exposes the historical anchor structurally but never injects it into query text."""
        rewriter = TurnRewriterService()
        result = rewriter.rewrite_single(
            RewriteRequest(
                session_id="RW-1",
                examiner_id="EXM-CHEM-01",
                history=(DialogueTurn("examiner", "核查专利CN202410154290.8的电解质方案。"),),
                current_query="它的离子电导率是多少？",
            )
        )
        self.assertEqual(result.historical_patent_anchors, ("CN202410154290.8",))
        self.assertEqual(result.explicit_patent_anchors, ())
        self.assertNotIn("CN202410154290.8", result.rewritten_query)

    def test_edition_id_token_is_not_misread_as_patent_anchor(self) -> None:
        """PAT-CN2024101542-REV1 must not yield a spurious CN2024101542 patent-number anchor."""
        rewriter = TurnRewriterService()
        result = rewriter.rewrite_single(
            RewriteRequest(
                session_id="RW-2",
                examiner_id="EXM-CHEM-01",
                history=(DialogueTurn("assistant", "已定位PAT-CN2024101542-REV1权利要求1。"),),
                current_query="该参数是多少？",
            )
        )
        self.assertNotIn("CN2024101542", result.historical_patent_anchors)

    def test_valid_historical_anchor_is_scoped_and_grounded_with_offsets(self) -> None:
        """A live historical anchor locks retrieval onto that case and returns exact citations."""
        receipt = self.tribunal.examine_turn(self._followup_on_1542())
        self.assertEqual(receipt.anchor_status, "ANCHOR_RESOLVED")
        self.assertEqual(receipt.answer_status, "GROUNDED_ANSWER")
        self.assertTrue(receipt.all_offsets_verified)
        self.assertEqual(
            {a["doc_id"] for a in receipt.resolved_anchors},
            {"PAT-CN2024101542"},
        )
        self.assertTrue(receipt.citations)
        self.assertTrue(
            all(cit["doc_id"] == "PAT-CN2024101542" for cit in receipt.citations)
        )

    def test_withdrawn_edition_anchor_refuses_empty_citations_and_no_neighbor_substitution(
        self,
    ) -> None:
        """After withdrawal the stale anchor refuses, returns no citations/hits, and never substitutes."""
        before = self.tribunal.examine_turn(self._followup_on_1542())
        self.assertEqual(before.answer_status, "GROUNDED_ANSWER")

        self.tribunal.invalidate_edition_and_propagate(
            edition_id="PAT-CN2024101542-REV1",
            expected_lock_version=1,
            reason="applicant_withdrawal",
            target_status="WITHDRAWN",
        )

        after = self.tribunal.examine_turn(self._followup_on_1542(turn_index=3))
        self.assertEqual(after.answer_status, "REFUSED_STALE_ANCHOR_NEEDS_CASE_NUMBER")
        self.assertEqual(after.citations, ())
        self.assertEqual(after.hits, ())
        self.assertIn("补充", after.answer_text)
        # Invisible application number must not survive in the retrieval prompt.
        self.assertNotIn("CN202410154290.8", after.rewritten_query)
        # No neighboring patent may take the place of the discarded anchor.
        self.assertEqual(
            [c for c in after.citations if c["doc_id"] != "PAT-CN2024101542"],
            [],
        )
        self.assertEqual(after.anchor_status, "ANCHOR_UNRESOLVED")

    def test_dismissed_anchor_is_recorded_in_ledger_with_epochs_and_version_state(self) -> None:
        """The anchor dismissal ledger keeps the old anchor plus live permission/version status."""
        self.tribunal.invalidate_edition_and_propagate(
            edition_id="PAT-CN2024101542-REV1",
            expected_lock_version=1,
            reason="applicant_withdrawal",
            target_status="WITHDRAWN",
        )
        receipt = self.tribunal.examine_turn(self._followup_on_1542())
        ledger = self.db.list_anchor_dismissals(receipt_id=receipt.receipt_id)
        self.assertEqual(len(ledger), 1)
        entry = ledger[0]
        self.assertEqual(entry["anchor_application_no"], "CN202410154290.8")
        self.assertEqual(entry["anchor_origin"], "HISTORICAL_DIALOGUE")
        self.assertEqual(entry["resolved_doc_id"], "PAT-CN2024101542")
        self.assertEqual(entry["disposition"], "DISCARDED")
        self.assertEqual(entry["reason_code"], "WITHDRAWN")
        self.assertEqual(entry["version_epoch"], receipt.version_epoch)
        self.assertEqual(entry["acl_epoch"], receipt.acl_epoch)
        self.assertEqual(entry["lock_version"], 2)
        self.assertIn("WITHDRAWN", entry["edition_status"])

        summary = self.tribunal.audit_docket()
        self.assertGreaterEqual(summary.anchor_dismissed_count, 1)
        self.assertGreaterEqual(summary.anchor_case_number_request_count, 1)

    def test_acl_downgrade_makes_historical_anchor_invisible_and_refuses_without_leakage(
        self,
    ) -> None:
        """Downgrading clearance below the anchored document's level invalidates the anchor safely."""
        # EXM-PUB-03 has level 0 / H01M scope; anchor references level-2 PAT-CN2024101542.
        request = TribunalQueryRequest(
            session_id="ANCHOR-ACL",
            examiner_id="EXM-PUB-03",
            as_of=AS_OF,
            history=(DialogueTurn("examiner", "请核查专利CN202410154290.8的固态电解质方案。"),),
            current_query="该电解质的离子电导率是多少？",
            turn_index=2,
        )
        receipt = self.tribunal.examine_turn(request)
        self.assertEqual(receipt.answer_status, "REFUSED_STALE_ANCHOR_NEEDS_CASE_NUMBER")
        self.assertEqual(receipt.citations, ())
        self.assertNotIn("CN202410154290.8", receipt.rewritten_query)
        dismissed = {d["anchor_application_no"]: d for d in receipt.dismissed_anchors}
        self.assertIn("CN202410154290.8", dismissed)
        self.assertEqual(dismissed["CN202410154290.8"]["reason_code"], "CLEARANCE_INSUFFICIENT")

    def test_explicit_current_anchor_to_no_access_patent_refuses_and_kept_out_of_prompt(
        self,
    ) -> None:
        """An explicit anchor the examiner cannot read triggers a case-number refusal, no leakage."""
        request = TribunalQueryRequest(
            session_id="ANCHOR-SECRET",
            examiner_id="EXM-CHEM-01",
            as_of=AS_OF,
            current_query="请给出专利CN202410397705.6的混合键合机密工艺参数。",
        )
        receipt = self.tribunal.examine_turn(request)
        self.assertEqual(
            receipt.answer_status,
            "REFUSED_ANCHOR_NOT_ACCESSIBLE_NEEDS_CASE_NUMBER",
        )
        self.assertEqual(receipt.citations, ())
        self.assertNotIn("CN202410397705.6", receipt.rewritten_query)
        ledger = self.db.list_anchor_dismissals(receipt_id=receipt.receipt_id)
        self.assertTrue(any(row["anchor_application_no"] == "CN202410397705.6" for row in ledger))
        # The invisible application number must never reach the persisted retrieval prompt either.
        persisted = self.db.list_tribunal_receipts(session_id="ANCHOR-SECRET")
        self.assertEqual(len(persisted), 1)
        self.assertNotIn("CN202410397705.6", persisted[0]["rewritten_query"])
        self.assertNotIn(
            "CN202410397705.6",
            persisted[0]["payload"]["rewritten_query"],
        )

    def test_explicit_valid_anchor_scopes_retrieval_to_that_document_only(self) -> None:
        """A viewable explicit anchor returns grounded evidence confined to that document."""
        request = TribunalQueryRequest(
            session_id="ANCHOR-VALID",
            examiner_id="EXM-CHEM-01",
            as_of=AS_OF,
            current_query="专利CN202410088123.4的正极材料残余Li2CO3质量分数是多少？",
        )
        receipt = self.tribunal.examine_turn(request)
        self.assertEqual(receipt.answer_status, "GROUNDED_ANSWER")
        self.assertTrue(receipt.all_offsets_verified)
        self.assertEqual(
            {a["application_no"] for a in receipt.resolved_anchors},
            {"CN202410088123.4"},
        )
        self.assertTrue(receipt.citations)
        self.assertTrue(all(c["doc_id"] == "PAT-CN2024100881" for c in receipt.citations))

    def test_unknown_application_number_requests_case_number_and_empty_citations(self) -> None:
        """An unrecognized explicit case number yields an unknown-anchor refusal with empty citations."""
        request = TribunalQueryRequest(
            session_id="ANCHOR-UNKNOWN",
            examiner_id="EXM-CHEM-01",
            as_of=AS_OF,
            current_query="专利CN209999999999.0的工艺窗口是多少？",
        )
        receipt = self.tribunal.examine_turn(request)
        self.assertEqual(receipt.answer_status, "REFUSED_ANCHOR_UNKNOWN_NEEDS_CASE_NUMBER")
        self.assertEqual(receipt.citations, ())
        self.assertNotIn("CN209999999999.0", receipt.rewritten_query)

    def test_general_query_without_anchor_still_retrieves_across_permitted_corpus(self) -> None:
        """Non-anchor questions keep the original cross-corpus permitted retrieval behavior."""
        request = TribunalQueryRequest(
            session_id="ANCHOR-NONE",
            examiner_id="EXM-CHEM-01",
            as_of=AS_OF,
            current_query="高镍正极材料LiNi0.8Co0.1Mn0.1O2双层梯度包覆与残余Li2CO3",
        )
        receipt = self.tribunal.examine_turn(request)
        self.assertEqual(receipt.anchor_status, "NO_ANCHOR")
        self.assertEqual(receipt.answer_status, "GROUNDED_ANSWER")
        self.assertTrue(receipt.citations)

    def test_batch_invariance_holds_with_anchor_guarding(self) -> None:
        """Anchor guarding remains deterministic across single vs batch execution (TRAP-53)."""
        requests = [
            self._followup_on_1542(),
            TribunalQueryRequest(
                session_id="ANCHOR-B2",
                examiner_id="EXM-CHEM-01",
                as_of=AS_OF,
                current_query="高镍正极材料LiNi0.8Co0.1Mn0.1O2双层包覆残余Li2CO3",
                use_cache=False,
            ),
        ]
        self.assertTrue(self.tribunal.verify_end_to_end_batch_invariance(requests))


if __name__ == "__main__":
    unittest.main()
