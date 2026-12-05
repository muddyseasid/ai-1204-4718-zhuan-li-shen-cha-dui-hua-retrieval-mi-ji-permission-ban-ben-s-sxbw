"""Probe script (kept outside the package) to validate anchor-invalidation acceptance rules."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from patent_rag_vault.core.vault_db import VaultDB
from patent_rag_vault.rag_tribunal import RagTribunalService, TribunalQueryRequest
from patent_rag_vault.turn_rewriter import DialogueTurn

BASELINE = ROOT / "sample_data" / "patent_corpus_baseline.json"
POLICY = ROOT / "configs" / "vault_policy.json"

AS_OF = "2025-08-15T12:00:00Z"


def main() -> None:
    db = VaultDB(":memory:")
    db.seed_from_baseline_file(BASELINE)
    tribunal = RagTribunalService.from_vault_and_policy(db, POLICY)

    # Turn 1: establish anchor CN202410154290.8 (PAT-CN2024101542, REV1) in dialogue history.
    history = (
        DialogueTurn("examiner", "请核查专利CN202410154290.8的硫化物固态电解质Li5.8PS方案。"),
        DialogueTurn("assistant", "已定位PAT-CN2024101542-REV1相关权利要求。"),
    )
    followup = TribunalQueryRequest(
        session_id="PROBE-1",
        examiner_id="EXM-CHEM-01",
        as_of=AS_OF,
        history=history,
        current_query="该电解质在湿度15%环境下的H2S释放量是多少？",
        turn_index=2,
    )

    before = tribunal.examine_turn(followup)
    print("== before withdrawal ==")
    print("anchor_status:", before.anchor_status)
    print("resolved:", json.dumps(before.resolved_anchors, ensure_ascii=False))
    print("cited editions:", sorted({c["edition_id"] for c in before.citations}))
    print("answer_status:", before.answer_status)

    # Withdraw the anchored edition.
    tribunal.invalidate_edition_and_propagate(
        edition_id="PAT-CN2024101542-REV1",
        expected_lock_version=1,
        reason="applicant_withdrawal_probe",
        target_status="WITHDRAWN",
    )

    after = tribunal.examine_turn(followup)
    print("\n== after withdrawal (historical anchor now stale) ==")
    print("anchor_status:", after.anchor_status)
    print("answer_status:", after.answer_status)
    print("citations:", after.citations)
    print("hits:", len(after.hits))
    print("rewritten_query:", after.rewritten_query)
    print("contains stale application no in query:", "CN202410154290.8" in after.rewritten_query)
    print("dismissed:", json.dumps(after.dismissed_anchors, ensure_ascii=False, indent=1))

    ledger = db.list_anchor_dismissals(session_id="PROBE-1")
    print("\n== anchor dismissal ledger ==")
    for row in ledger:
        print(json.dumps(row, ensure_ascii=False))

    # Explicit current-query anchor on an inaccessible (secret) patent -> refusal, no leakage.
    secret_req = TribunalQueryRequest(
        session_id="PROBE-2",
        examiner_id="EXM-CHEM-01",
        as_of=AS_OF,
        current_query="请给出专利CN202410397705.6的混合键合机密工艺参数。",
        turn_index=1,
    )
    secret = tribunal.examine_turn(secret_req)
    print("\n== explicit anchor to no-access patent ==")
    print("answer_status:", secret.answer_status)
    print("citations:", secret.citations)
    print("rewritten_query:", secret.rewritten_query)
    print("leaked no:", "CN202410397705.6" in secret.rewritten_query)

    # Explicit anchor that stays valid -> grounded, scoped to that doc only.
    valid_req = TribunalQueryRequest(
        session_id="PROBE-3",
        examiner_id="EXM-CHEM-01",
        as_of=AS_OF,
        current_query="专利CN202410088123.4的正极材料残余Li2CO3质量分数是多少？",
        turn_index=1,
    )
    valid = tribunal.examine_turn(valid_req)
    print("\n== explicit valid anchor ==")
    print("answer_status:", valid.answer_status)
    print("scope doc ids:", valid.resolved_anchors)
    print("cited docs:", sorted({c["doc_id"] for c in valid.citations}))
    print("all offsets verified:", valid.all_offsets_verified)

    db.close()


if __name__ == "__main__":
    main()
