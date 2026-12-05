"""Live anchor guard re-validating dialogue patent/version anchors against ACL and edition state.

Multi-turn follow-up questions inherit patent/version anchors from dialogue history. After an
ACL downgrade/revocation or an edition withdrawal/invalidation those historical anchors are
stale. This module enforces:

* invisible content never leaks into the rewritten query or retrieval prompt;
* neighboring patents are never substituted for a discarded anchor;
* a turn that can still be locked onto a viewable current object is answered with exact
  source-position citations on that object;
* otherwise the examiner is asked to supply a case number and an empty-citation refusal is
  returned, while every discarded anchor is written to the anchor dismissal ledger.
"""

from __future__ import annotations

from patent_rag_vault.acl_pre_filter.clearance_gate import evaluate_document_access
from patent_rag_vault.acl_pre_filter.contracts import DocumentAclRecord
from patent_rag_vault.acl_pre_filter.service import AclPreFilterService
from patent_rag_vault.core.vault_db import VaultDB
from patent_rag_vault.rag_tribunal.contracts import (
    ANCHOR_DISPOSITION_DISCARDED,
    ANCHOR_ORIGIN_EXPLICIT,
    ANCHOR_ORIGIN_HISTORICAL,
    ANSWER_REFUSED_ANCHOR_NOT_ACCESSIBLE,
    ANSWER_REFUSED_ANCHOR_UNKNOWN,
    ANSWER_REFUSED_STALE_ANCHOR,
    AnchorDismissalRecord,
    AnchorGuardDecision,
    ResolvedAnchor,
)
from patent_rag_vault.turn_rewriter.contracts import RewrittenQuery
from patent_rag_vault.turn_rewriter.resolver import PATENT_NO_RE
from patent_rag_vault.version_invalidator.service import VersionInvalidatorService


class AnchorGuard:
    """Stateless per-turn validator binding dialogue anchors to live viewable patent objects."""

    def __init__(
        self,
        vault_db: VaultDB,
        acl_service: AclPreFilterService,
        version_service: VersionInvalidatorService,
    ) -> None:
        self.vault_db = vault_db
        self.acl_service = acl_service
        self.version_service = version_service

    def _strip_application_no(self, query_text: str, application_no: str) -> str:
        """Remove every occurrence of an inaccessible application number from a retrieval prompt."""

        def _repl(match: object) -> str:
            return "" if match.group(0) == application_no else match.group(0)  # type: ignore[attr-defined]

        cleaned = PATENT_NO_RE.sub(_repl, query_text)
        return " ".join(cleaned.split())

    def evaluate(
        self,
        rewritten: RewrittenQuery,
        as_of: str,
        acl_epoch: int,
        version_epoch: int,
        permitted_doc_ids: tuple[str, ...],
    ) -> AnchorGuardDecision:
        """Validate explicit and historical anchors and produce a sanitized, scope-bound decision."""
        grant = self.acl_service.get_examiner_clearance(rewritten.examiner_id)
        permitted_set = set(permitted_doc_ids)

        # Preserve first-seen order while de-duplicating across explicit + historical anchors.
        ordered_anchors: list[tuple[str, str]] = []
        seen_anchors: set[str] = set()
        for application_no in rewritten.explicit_patent_anchors:
            if application_no not in seen_anchors:
                seen_anchors.add(application_no)
                ordered_anchors.append((application_no, ANCHOR_ORIGIN_EXPLICIT))
        for application_no in rewritten.historical_patent_anchors:
            if application_no not in seen_anchors:
                seen_anchors.add(application_no)
                ordered_anchors.append((application_no, ANCHOR_ORIGIN_HISTORICAL))

        if not ordered_anchors:
            return AnchorGuardDecision(
                status_code="NO_ANCHOR",
                sanitized_query=rewritten.rewritten_query,
                scope_doc_ids=(),
                resolved_anchors=(),
                dismissal_records=(),
                refusal_status="",
                refusal_message="",
            )

        sanitized_query = rewritten.rewritten_query
        resolved: list[ResolvedAnchor] = []
        resolved_doc_ids: list[str] = []
        dismissals: list[AnchorDismissalRecord] = []
        refusal_status = ""
        refusal_message = ""

        for application_no, origin in ordered_anchors:
            doc_row = self.vault_db.get_document_by_application_no(application_no)

            if doc_row is None:
                reason_code = "ANCHOR_CASE_NOT_FOUND"
                detail = (
                    f"对话锚点 {application_no} 在专利台账中无对应申请案，"
                    "无法锁定可查阅对象，需审查员补充有效案号。"
                )
                sanitized_query = self._strip_application_no(sanitized_query, application_no)
                dismissals.append(
                    AnchorDismissalRecord(
                        anchor_application_no=application_no,
                        anchor_origin=origin,
                        resolved_doc_id="",
                        disposition=ANCHOR_DISPOSITION_DISCARDED,
                        reason_code=reason_code,
                        reason_detail=detail,
                        acl_epoch=acl_epoch,
                        version_epoch=version_epoch,
                        lock_version=0,
                        edition_status="",
                    )
                )
                if origin == ANCHOR_ORIGIN_EXPLICIT:
                    refusal_status = ANSWER_REFUSED_ANCHOR_UNKNOWN
                    refusal_message = (
                        f"【需补充案号】当前问题指定的案号 {application_no} 不存在或无法识别，"
                        "请补充准确的专利申请号/案号后再提问；本次不返回任何引文。"
                    )
                continue

            doc_id = str(doc_row["doc_id"])
            doc_record = DocumentAclRecord(
                doc_id=doc_id,
                department_code=str(doc_row["department_code"]),
                security_level=int(doc_row["security_level"]),
                ipc_class=str(doc_row["ipc_class"]),
            )
            allowed, denied_rec = evaluate_document_access(grant, doc_record)
            edition_rows = self.vault_db.list_editions(doc_id=doc_id)
            latest_lock = max((int(row["lock_version"]) for row in edition_rows), default=0)
            edition_status = ";".join(
                f"{row['edition_id']}:{row['status']}" for row in edition_rows
            )

            if not allowed:
                assert denied_rec is not None
                detail = (
                    f"对话锚点 {application_no}（{doc_id}）当前对审查员不可见："
                    f"{denied_rec.reason_code} - {denied_rec.detail}"
                )
                sanitized_query = self._strip_application_no(sanitized_query, application_no)
                dismissals.append(
                    AnchorDismissalRecord(
                        anchor_application_no=application_no,
                        anchor_origin=origin,
                        resolved_doc_id=doc_id,
                        disposition=ANCHOR_DISPOSITION_DISCARDED,
                        reason_code=denied_rec.reason_code,
                        reason_detail=detail,
                        acl_epoch=acl_epoch,
                        version_epoch=version_epoch,
                        lock_version=latest_lock,
                        edition_status=edition_status,
                    )
                )
                if origin == ANCHOR_ORIGIN_EXPLICIT:
                    refusal_status = ANSWER_REFUSED_ANCHOR_NOT_ACCESSIBLE
                    refusal_message = (
                        f"【需补充案号】当前问题指定的案号 {application_no} 不在您当前可查阅的密级/"
                        "部组/IPC 权限范围内，无法提供该对象的任何内容或引文；"
                        "如确需查询，请补充有权限的有效案号。"
                    )
                continue

            # ACL permitted: re-validate version state at the requested point in time.
            snapshot = self.version_service.resolve_active_editions(
                permitted_doc_ids=(doc_id,),
                as_of=as_of,
            )
            if not snapshot.active_editions:
                blocked = snapshot.blocked_editions
                reason_code = blocked[0].status if blocked else "NO_ACTIVE_EDITION"
                block_detail = "; ".join(blk.block_reason for blk in blocked) or (
                    f"案号 {application_no} 在 {as_of} 无生效版本"
                )
                detail = (
                    f"对话锚点 {application_no}（{doc_id}）的版本已失效/撤回或在查询时点无生效窗口：{block_detail}"
                )
                sanitized_query = self._strip_application_no(sanitized_query, application_no)
                dismissals.append(
                    AnchorDismissalRecord(
                        anchor_application_no=application_no,
                        anchor_origin=origin,
                        resolved_doc_id=doc_id,
                        disposition=ANCHOR_DISPOSITION_DISCARDED,
                        reason_code=reason_code,
                        reason_detail=detail,
                        acl_epoch=acl_epoch,
                        version_epoch=version_epoch,
                        lock_version=latest_lock,
                        edition_status=edition_status,
                    )
                )
                if origin == ANCHOR_ORIGIN_EXPLICIT:
                    refusal_status = ANSWER_REFUSED_STALE_ANCHOR
                    refusal_message = (
                        f"【需补充案号】当前问题指定的案号 {application_no} 在 {as_of} "
                        "无现行有效版本（已撤回/失效/被替代），无法据此答复；"
                        "请补充现行有效案号或版本后再提问，本次返回空引文。"
                    )
                continue

            active_edition_ids = tuple(ed.edition_id for ed in snapshot.active_editions)
            resolved.append(
                ResolvedAnchor(
                    application_no=application_no,
                    anchor_origin=origin,
                    doc_id=doc_id,
                    active_edition_ids=active_edition_ids,
                )
            )
            if doc_id not in resolved_doc_ids:
                resolved_doc_ids.append(doc_id)

        # Historical-only anchors that all fell through: the turn cannot be locked onto a
        # viewable current object. Demand a case number instead of substituting a neighbor.
        if not resolved and not refusal_status:
            stale_nos = [d.anchor_application_no for d in dismissals]
            refusal_status = ANSWER_REFUSED_STALE_ANCHOR
            refusal_message = (
                "【需补充案号】多轮对话沿用的历史专利锚点"
                f"（{ '、'.join(stale_nos) if stale_nos else '无' }）"
                "已因权限降权/撤回或版本失效而不可用，且当前问题未提供可查阅的现行案号；"
                "系统不会以相邻专利顶替，请补充明确的专利申请号/案号后重新提问。本次返回空引文。"
            )

        if resolved and not refusal_status:
            status_code = "ANCHOR_RESOLVED"
        elif resolved and refusal_status:
            # Explicit anchor failed while another anchor resolved: the explicit refusal wins for
            # safety, and retrieval is still confined to the resolved object(s).
            status_code = "ANCHOR_PARTIALLY_RESOLVED"
        else:
            status_code = "ANCHOR_UNRESOLVED"

        return AnchorGuardDecision(
            status_code=status_code,
            sanitized_query=sanitized_query,
            scope_doc_ids=tuple(sorted(resolved_doc_ids)),
            resolved_anchors=tuple(resolved),
            dismissal_records=tuple(dismissals),
            refusal_status=refusal_status,
            refusal_message=refusal_message,
        )
