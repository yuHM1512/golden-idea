from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models.actual_benefit import ActualBenefitEvaluation, DeptActualBenefitEvaluation
from app.models.payment import PaymentSlip
from app.models.idea import Idea, IdeaStatus
from app.models.labor_second_price import LaborSecondPrice
from app.models.review import IdeaReview, ReviewAction, ReviewLevel
from app.models.score import IdeaScore, K2Type, K3MeasureType
from app.models.score_revision import IdeaScoreRevision
from app.models.score_criteria import ScoreCriteria
from app.models.standardized_idea_replication import StandardizedIdeaReplication
from app.models.user import User
from app.routers.ideas import build_attachment_file_url, sync_idea_attachments_from_drive
from app.routers.payments import _assign_register_reward_code, _get_or_create_payment_slip
from app.services.app_settings import get_json_setting
from app.services.email_notifications import send_approval_stage_email
from app.services.roles import has_role, is_digitization_category, primary_role, user_roles
from app.services.report_period import default_report_period, effective_report_period
from app.time_utils import now_utc, to_display_tz
from app.schemas import (
    ActualBenefitInput,
    ActualBenefitView,
    ApprovalActualBenefitInput,
    ApprovalAttachmentView,
    ApprovalIdeaDetail,
    ApprovalIdeaItem,
    ApprovalMetrics,
    ApprovalReplicationItem,
    ApprovalReplicationQueueResponse,
    ApprovalQueueResponse,
    ApprovalReviewView,
    ApprovalScoreInput,
    ApprovalScoreView,
    ApprovalSubmitRequest,
    DeptScoreEditRequest,
    IeScoreEditRequest,
    IeReviewEditRequest,
    BodRegisterApprovalRequest,
    CouncilFinalScoreRequest,
    ReplicationApprovalRequest,
    ReviewHistoryResponse,
)

router = APIRouter(prefix="/reviews", tags=["reviews"])

LABOR_SECOND_PRICES_KEY = "labor_second_prices"
DEFAULT_LABOR_SECOND_PRICE = 6.14

IE_RESULT_BCT_REJECTED = "BCT_REJECTED"
IE_RESULT_UNIT_REVIEW = "UNIT_REVIEW"
IE_RESULT_APPROVED_NO_STANDARDIZATION = "APPROVED_NO_STANDARDIZATION"
IE_RESULT_APPROVED_STANDARDIZATION = "APPROVED_STANDARDIZATION"
IE_RESULT_TYPES = {
    IE_RESULT_BCT_REJECTED,
    IE_RESULT_UNIT_REVIEW,
    IE_RESULT_APPROVED_NO_STANDARDIZATION,
    IE_RESULT_APPROVED_STANDARDIZATION,
}
REGISTER_SLIP_ELIGIBLE_IE_TYPES = {
    IE_RESULT_UNIT_REVIEW,
    IE_RESULT_APPROVED_NO_STANDARDIZATION,
    IE_RESULT_APPROVED_STANDARDIZATION,
}
COUNCIL_FINAL_ELIGIBLE_IE_TYPES = {
    IE_RESULT_APPROVED_NO_STANDARDIZATION,
    IE_RESULT_APPROVED_STANDARDIZATION,
}
DEPT_REJECTED_DISPLAY = "DEPT_REJECTED"

DEPT_VISIBLE_STATUSES = {
    IdeaStatus.SUBMITTED.value,
    IdeaStatus.UNDER_REVIEW.value,
    IdeaStatus.DEPT_APPROVED.value,
    IdeaStatus.COUNCIL_REVIEW.value,
    IdeaStatus.LEADERSHIP_REVIEW.value,
    IdeaStatus.APPROVED.value,
    IdeaStatus.REWARDED.value,
    IdeaStatus.REJECTED.value,
}
IE_VISIBLE_STATUSES = {
    IdeaStatus.DEPT_APPROVED.value,
    IdeaStatus.COUNCIL_REVIEW.value,
    IdeaStatus.LEADERSHIP_REVIEW.value,
    IdeaStatus.APPROVED.value,
    IdeaStatus.REWARDED.value,
    IdeaStatus.REJECTED.value,
}
BOD_VISIBLE_STATUSES = {
    IdeaStatus.LEADERSHIP_REVIEW.value,
    IdeaStatus.APPROVED.value,
    IdeaStatus.REWARDED.value,
}


def _normalize_status(value: Any) -> str:
    if value is None:
        return ""
    return str(value).split(".")[-1]


def _normalize_ie_result_type(value: Any) -> str | None:
    normalized = str(value or "").strip().upper()
    legacy_map = {
        "XN XÉT DUYỆT": IE_RESULT_UNIT_REVIEW,
        "XN XET DUYET": IE_RESULT_UNIT_REVIEW,
        "ĐƠN VỊ TỰ XÉT DUYỆT": IE_RESULT_UNIT_REVIEW,
        "DON VI TU XET DUYET": IE_RESULT_UNIT_REVIEW,
        "BCT KHÔNG DUYỆT": IE_RESULT_BCT_REJECTED,
        "BCT KHONG DUYET": IE_RESULT_BCT_REJECTED,
    }
    normalized = legacy_map.get(normalized, normalized)
    return normalized or None


def _parse_json_list(raw_value: Any) -> list[str]:
    if not raw_value:
        return []
    try:
        parsed = json.loads(raw_value)
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _dump_json_list(values: Iterable[str]) -> str:
    return json.dumps([str(value) for value in values])


def _normalize_employee_code(value: Any) -> str:
    return str(value or "").strip().upper()


def _idea_contains_employee_code(idea: Idea, employee_code: str) -> bool:
    target_code = _normalize_employee_code(employee_code)
    if not target_code:
        return False
    if _normalize_employee_code(idea.employee_code) == target_code:
        return True
    try:
        participants = json.loads(idea.participants_json or "[]")
    except (TypeError, json.JSONDecodeError):
        return False
    if not isinstance(participants, list):
        return False
    return any(
        _normalize_employee_code((participant or {}).get("employee_code")) == target_code
        for participant in participants
        if isinstance(participant, dict)
    )


def _role_name(user: User | None) -> str:
    return primary_role(user_roles(user)) if user else "anonymous"


def _idea_uses_digital_review(idea: Idea | None) -> bool:
    return is_digitization_category(getattr(idea, "category", None))


def _find_user_by_employee_code(db: Session, employee_code: str) -> User | None:
    code = (employee_code or "").strip().upper()
    if not code:
        return None
    return db.query(User).options(joinedload(User.unit)).filter(func.upper(User.employee_code) == code).first()


def _require_user(db: Session, employee_code: str) -> User:
    code = (employee_code or "").strip().upper()
    if not code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Thiếu employee_code")
    user = _find_user_by_employee_code(db, code)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User không tồn tại")
    return user


def _scope_kind(user: User, idea: Idea | None = None) -> str:
    if has_role(user, "admin"):
        return "admin"
    if idea is not None:
        status_value = _normalize_status(idea.status)
        if has_role(user, "bod_manager") and status_value == IdeaStatus.LEADERSHIP_REVIEW.value:
            return "bod"
        if status_value in {IdeaStatus.DEPT_APPROVED.value, IdeaStatus.COUNCIL_REVIEW.value}:
            if _idea_uses_digital_review(idea) and has_role(user, "digital_manager"):
                return "ie"
            if not _idea_uses_digital_review(idea) and has_role(user, "ie_manager"):
                return "ie"
        if (
            has_role(user, "dept_manager") or has_role(user, "sub_dept_manager")
        ) and status_value in {IdeaStatus.SUBMITTED.value, IdeaStatus.UNDER_REVIEW.value}:
            return "dept"
    role = _role_name(user)
    if role in {"ie_manager", "digital_manager"} or has_role(user, "ie_manager") or has_role(user, "digital_manager"):
        return "ie"
    if role in {"dept_manager", "sub_dept_manager"} or has_role(user, "dept_manager") or has_role(user, "sub_dept_manager"):
        return "dept"
    if role == "bod_manager" or has_role(user, "bod_manager"):
        return "bod"
    if role == "unit_represent" or has_role(user, "unit_represent"):
        return "unit_represent"
    return "anonymous"


def _review_level(user: User, idea: Idea) -> Optional[ReviewLevel]:
    scope = _scope_kind(user, idea)
    if scope == "dept":
        return ReviewLevel.DEPT_HEAD
    if scope == "ie":
        return ReviewLevel.COUNCIL
    if scope == "bod":
        return ReviewLevel.LEADERSHIP
    if scope == "admin":
        status_value = _normalize_status(idea.status)
        if status_value in {IdeaStatus.SUBMITTED.value, IdeaStatus.UNDER_REVIEW.value}:
            return ReviewLevel.DEPT_HEAD
        if status_value in {IdeaStatus.DEPT_APPROVED.value, IdeaStatus.COUNCIL_REVIEW.value}:
            return ReviewLevel.COUNCIL
        if status_value == IdeaStatus.LEADERSHIP_REVIEW.value:
            return ReviewLevel.LEADERSHIP
    return None


def _visible_statuses(user: User) -> Optional[set[str]]:
    scope = _scope_kind(user)
    if scope in {"dept", "unit_represent"}:
        return DEPT_VISIBLE_STATUSES
    if scope == "ie":
        return IE_VISIBLE_STATUSES
    if scope == "bod":
        return BOD_VISIBLE_STATUSES
    return None


def _is_visible_to_user(user: User, idea: Idea) -> bool:
    status_value = _normalize_status(idea.status)
    if has_role(user, "admin"):
        return True
    if (has_role(user, "dept_manager") or has_role(user, "sub_dept_manager") or has_role(user, "unit_represent")) and idea.unit_id == user.unit_id:
        if status_value in DEPT_VISIBLE_STATUSES:
            return True
    if has_role(user, "ie_manager") and not _idea_uses_digital_review(idea):
        if status_value in IE_VISIBLE_STATUSES:
            return status_value != IdeaStatus.REJECTED.value or _latest_council_review_row(idea) is not None
    if has_role(user, "digital_manager") and _idea_uses_digital_review(idea):
        if status_value in IE_VISIBLE_STATUSES:
            return status_value != IdeaStatus.REJECTED.value or _latest_council_review_row(idea) is not None
    if has_role(user, "bod_manager") and status_value in BOD_VISIBLE_STATUSES:
        return True
    return False


def _is_visible_to_requested_role(user: User, idea: Idea, requested_role: str | None) -> bool:
    role = (requested_role or "").strip().lower()
    if not role:
        return _is_visible_to_user(user, idea)
    if role == "admin":
        return has_role(user, "admin")
    if role in {"dept_manager", "sub_dept_manager", "unit_represent"}:
        if not (has_role(user, role) or has_role(user, "admin")):
            return False
        return idea.unit_id == user.unit_id and _normalize_status(idea.status) in DEPT_VISIBLE_STATUSES
    if role in {"ie_manager", "digital_manager"}:
        if not (has_role(user, role) or has_role(user, "admin")):
            return False
        if role == "ie_manager" and _idea_uses_digital_review(idea):
            return False
        if role == "digital_manager" and not _idea_uses_digital_review(idea):
            return False
        status_value = _normalize_status(idea.status)
        if status_value not in IE_VISIBLE_STATUSES:
            return False
        if status_value == IdeaStatus.REJECTED.value and _latest_council_review_row(idea) is None:
            return False
        return _has_dept_level_score(idea)
    if role == "council_review":
        if not any(has_role(user, allowed_role) for allowed_role in {"ie_manager", "digital_manager", "bod_manager", "admin"}):
            return False
        status_value = _normalize_status(idea.status)
        if status_value not in IE_VISIBLE_STATUSES:
            return False
        return _has_dept_level_score(idea) and _latest_council_review_row(idea) is not None
    if role == "bod_manager":
        if not (has_role(user, "bod_manager") or has_role(user, "admin")):
            return False
        return _normalize_status(idea.status) in BOD_VISIBLE_STATUSES
    return _is_visible_to_user(user, idea)


def _can_review(user: User, idea: Idea) -> bool:
    scope = _scope_kind(user, idea)
    status_value = _normalize_status(idea.status)
    if scope == "dept":
        return idea.unit_id == user.unit_id and status_value in {IdeaStatus.SUBMITTED.value, IdeaStatus.UNDER_REVIEW.value}
    if scope == "ie":
        if _idea_uses_digital_review(idea):
            return (
                has_role(user, "digital_manager")
                and status_value in {IdeaStatus.DEPT_APPROVED.value, IdeaStatus.COUNCIL_REVIEW.value}
                and _has_dept_level_score(idea)
            )
        return (
            has_role(user, "ie_manager")
            and status_value in {IdeaStatus.DEPT_APPROVED.value, IdeaStatus.COUNCIL_REVIEW.value}
            and _has_dept_level_score(idea)
        )
    if scope == "bod":
        return status_value == IdeaStatus.LEADERSHIP_REVIEW.value and not bool(idea.bod_register_approved)
    if scope == "admin":
        return status_value in {
            IdeaStatus.SUBMITTED.value,
            IdeaStatus.UNDER_REVIEW.value,
            IdeaStatus.DEPT_APPROVED.value,
            IdeaStatus.COUNCIL_REVIEW.value,
            IdeaStatus.LEADERSHIP_REVIEW.value,
        }
    return False


def _next_status(scope: str, action: ReviewAction) -> IdeaStatus:
    if action == ReviewAction.REJECT:
        return IdeaStatus.REJECTED
    if scope == "dept":
        return IdeaStatus.DEPT_APPROVED
    if scope == "ie":
        return IdeaStatus.LEADERSHIP_REVIEW
    if scope == "bod":
        return IdeaStatus.APPROVED
    return IdeaStatus.UNDER_REVIEW


def _score_role_bucket(role: str) -> Optional[str]:
    if role in {"dept_manager", "sub_dept_manager"}:
        return "dept"
    if role in {"ie_manager", "digital_manager"}:
        return "ie"
    return None


def _score_bucket(score: IdeaScore) -> Optional[str]:
    if bool(score.is_final):
        return "ie"
    return _score_role_bucket(_role_name(score.scorer))


def _score_display_role(score: IdeaScore, idea: Idea | None = None) -> str:
    bucket = _score_bucket(score)
    if bucket == "ie":
        return "digital_manager" if _idea_uses_digital_review(idea) else "ie_manager"
    if bucket == "dept":
        scorer = score.scorer
        if has_role(scorer, "sub_dept_manager") and not has_role(scorer, "dept_manager"):
            return "sub_dept_manager"
        return "dept_manager"
    return _role_name(score.scorer)


def _criteria_lookup(db: Session) -> dict[str, dict[str, ScoreCriteria]]:
    rows = db.query(ScoreCriteria).filter(ScoreCriteria.is_active.is_(True)).all()
    lookup: dict[str, dict[str, ScoreCriteria]] = {}
    for row in rows:
        lookup.setdefault(row.criterion_key, {})[row.code] = row
    return lookup


def _sum_selected(criteria_group: dict[str, ScoreCriteria], codes: list[str], detail: str) -> int:
    total = 0
    for code in codes:
        row = criteria_group.get(code)
        if row is None:
            raise HTTPException(status_code=400, detail=f"{detail}: mã tiêu chí {code} không hợp lệ")
        total += row.score
    return total


def _normalize_k2_type(raw_value: str) -> str:
    normalized = (raw_value or "").strip().upper()
    if normalized in {K2Type.NORMAL_EASY.value, K2Type.EASY.value}:
        return K2Type.EASY.value
    if normalized in {K2Type.NORMAL_HARD.value, K2Type.HARD.value}:
        return K2Type.HARD.value
    return normalized


def _calculate_score(db: Session, payload: ApprovalScoreInput) -> dict[str, Any]:
    criteria = _criteria_lookup(db)

    k1 = criteria.get("K1", {}).get(payload.k1_type.value)
    if k1 is None:
        raise HTTPException(status_code=400, detail="K1 không hợp lệ")
    k1_score = k1.score

    k2_type = _normalize_k2_type(payload.k2_type)
    if k2_type not in {K2Type.EASY.value, K2Type.HARD.value}:
        raise HTTPException(status_code=400, detail="K2 phải chọn Dễ hoặc Khó")
    k2_group_key = "K2_EASY" if k2_type == K2Type.EASY.value else "K2_HARD"
    k2_selected_codes = [str(code) for code in payload.k2_selected_codes]
    k2_score = _sum_selected(criteria.get(k2_group_key, {}), k2_selected_codes, "K2")

    k3_selected_codes = [str(code) for code in payload.k3_selected_codes]
    k3_option_code = payload.k3_option_code
    k3_score = 0
    k3_value = payload.k3_value

    if payload.k3_measure_type == K3MeasureType.UNMEASURABLE:
        k3_score = _sum_selected(criteria.get("K3_UNMEASURABLE", {}), k3_selected_codes, "K3")
        k3_option_code = None
        k3_value = None
    else:
        if not k3_option_code:
            raise HTTPException(status_code=400, detail="K3 đo lường được phải chọn mức giá trị")
        group_key = "K3_TIME_SAVED" if payload.k3_measure_type == K3MeasureType.TIME_SAVED else "K3_COST_SAVED"
        option = criteria.get(group_key, {}).get(k3_option_code)
        if option is None:
            raise HTTPException(status_code=400, detail="K3: mức giá trị không hợp lệ")
        k3_score = option.score
        k3_selected_codes = []
        k3_value = None

    total_score = k1_score + k2_score + k3_score
    return {
        "k1_type": payload.k1_type.value,
        "k1_score": k1_score,
        "k1_note": payload.k1_note,
        "k2_type": k2_type,
        "k2_score": k2_score,
        "k2_selected_codes": _dump_json_list(k2_selected_codes),
        "k2_time_frame": None,
        "k2_note": payload.k2_note,
        "k3_measure_type": payload.k3_measure_type.value,
        "k3_option_code": k3_option_code,
        "k3_selected_codes": _dump_json_list(k3_selected_codes),
        "k3_score": k3_score,
        "k3_value": k3_value,
        "k3_note": payload.k3_note,
        "total_score": total_score,
    }


def _format_score(score: IdeaScore, idea: Idea | None = None) -> ApprovalScoreView:
    scorer = score.scorer
    return ApprovalScoreView(
        id=score.id,
        scorer_id=score.scorer_id,
        scorer_name=scorer.full_name if scorer else f"User {score.scorer_id}",
        scorer_role=_score_display_role(score, idea),
        k1_type=_normalize_status(score.k1_type),
        k1_score=score.k1_score,
        k1_note=score.k1_note,
        k2_type=_normalize_status(score.k2_type),
        k2_score=score.k2_score,
        k2_selected_codes=_parse_json_list(score.k2_selected_codes),
        k2_time_frame=score.k2_time_frame,
        k2_note=score.k2_note,
        k3_measure_type=_normalize_status(score.k3_measure_type),
        k3_option_code=score.k3_option_code,
        k3_selected_codes=_parse_json_list(score.k3_selected_codes),
        k3_score=score.k3_score,
        k3_value=score.k3_value,
        k3_note=score.k3_note,
        total_score=score.total_score,
        is_final=score.is_final,
        scored_at=score.scored_at,
    )


def _format_review(review: IdeaReview) -> ApprovalReviewView:
    reviewer = review.reviewer
    return ApprovalReviewView(
        id=review.id,
        reviewer_id=review.reviewer_id,
        reviewer_name=reviewer.full_name if reviewer else f"User {review.reviewer_id}",
        reviewer_role=_role_name(reviewer),
        level=_normalize_status(review.level),
        action=_normalize_status(review.action),
        comment=review.comment,
        recommend_unit_reward=bool(review.recommend_unit_reward),
        council_result_type=_normalize_ie_result_type(review.council_result_type),
        reviewed_at=review.reviewed_at,
    )


def _format_attachment(attachment) -> ApprovalAttachmentView:
    return ApprovalAttachmentView(
        id=attachment.id,
        original_filename=attachment.original_filename,
        file_type=attachment.file_type,
        file_size=attachment.file_size,
        file_url=build_attachment_file_url(attachment),
        external_url=attachment.external_url,
        attachment_type=(attachment.attachment_type or "after"),
        uploaded_at=attachment.uploaded_at,
    )


def _format_actual_benefit(evaluation: ActualBenefitEvaluation | None) -> ActualBenefitView | None:
    if evaluation is None:
        return None
    evaluator = evaluation.evaluator
    return ActualBenefitView(
        id=evaluation.id,
        idea_id=evaluation.idea_id,
        evaluator_id=evaluation.evaluator_id,
        evaluator_name=evaluator.full_name if evaluator else f"User {evaluation.evaluator_id}",
        before_seconds=evaluation.before_seconds,
        after_seconds=evaluation.after_seconds,
        improvement_percent=evaluation.improvement_percent,
        quantity=evaluation.quantity,
        labor_second_price=evaluation.labor_second_price,
        benefit_value=evaluation.benefit_value,
        note=evaluation.note,
        evaluated_at=evaluation.evaluated_at,
    )


def _has_measurable_ie_score(idea: Idea) -> bool:
    for score in idea.scores:
        if _score_bucket(score) == "ie" and _normalize_status(score.k3_measure_type) in {
            K3MeasureType.TIME_SAVED.value,
            K3MeasureType.COST_SAVED.value,
        }:
            return True
    return False


def _idea_submitted_year(idea: Idea) -> int | None:
    submitted = to_display_tz(idea.submitted_at)
    if submitted is None:
        return None
    return submitted.year


def _resolve_labor_second_price(db: Session, idea: Idea, fallback: float = DEFAULT_LABOR_SECOND_PRICE) -> float:
    submitted_year = _idea_submitted_year(idea)
    if submitted_year is None:
        return fallback
    row = db.query(LaborSecondPrice).filter(LaborSecondPrice.year == submitted_year).first()
    if row is not None and row.labor_second_price >= 0:
        return float(row.labor_second_price)
    raw_items = get_json_setting(LABOR_SECOND_PRICES_KEY, default=None, db=db)
    if not isinstance(raw_items, list):
        return fallback
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            if int(item.get("year")) != submitted_year:
                continue
            price = float(item.get("labor_second_price"))
        except (TypeError, ValueError):
            continue
        if price >= 0:
            return price
    return fallback


def _upsert_actual_benefit_record(
    db: Session,
    *,
    idea: Idea,
    user: User,
    payload: ApprovalActualBenefitInput | ActualBenefitInput,
) -> ActualBenefitEvaluation:
    if _scope_kind(user, idea) not in {"ie", "admin"}:
        raise HTTPException(status_code=403, detail="Chỉ IE hoặc admin được đánh giá giá trị làm lợi thực tế")
    status_value = _normalize_status(idea.status)
    if status_value not in {
        IdeaStatus.DEPT_APPROVED.value,
        IdeaStatus.COUNCIL_REVIEW.value,
        IdeaStatus.LEADERSHIP_REVIEW.value,
        IdeaStatus.APPROVED.value,
        IdeaStatus.REWARDED.value,
    }:
        raise HTTPException(status_code=400, detail="Chỉ đánh giá sau khi IE đã xác nhận đạt")
    if not (_scope_kind(user) == "ie" or _has_measurable_ie_score(idea)):
        raise HTTPException(status_code=400, detail="Chỉ áp dụng cho ý tưởng IE đánh giá là đo lường được")
    if payload.before_seconds <= 0:
        raise HTTPException(status_code=400, detail="Trước cải tiến phải lớn hơn 0")
    if payload.after_seconds < 0:
        raise HTTPException(status_code=400, detail="Sau cải tiến không được âm")
    if payload.after_seconds > payload.before_seconds:
        raise HTTPException(status_code=400, detail="Sau cải tiến không được lớn hơn trước cải tiến")
    if payload.quantity < 0:
        raise HTTPException(status_code=400, detail="Số lượng không được âm")
    if payload.labor_second_price < 0:
        raise HTTPException(status_code=400, detail="Đơn giá giây CN không được âm")

    effective_labor_second_price = _resolve_labor_second_price(db, idea, fallback=payload.labor_second_price)
    improvement_percent = ((payload.before_seconds - payload.after_seconds) / payload.before_seconds) * 100
    benefit_value = (payload.before_seconds - payload.after_seconds) * payload.quantity * effective_labor_second_price

    evaluation = idea.actual_benefit
    if evaluation is None:
        evaluation = ActualBenefitEvaluation(idea_id=idea.id, evaluator_id=user.id)
        db.add(evaluation)

    evaluation.evaluator_id = user.id
    evaluation.before_seconds = payload.before_seconds
    evaluation.after_seconds = payload.after_seconds
    evaluation.improvement_percent = improvement_percent
    evaluation.quantity = payload.quantity
    evaluation.labor_second_price = effective_labor_second_price
    evaluation.benefit_value = benefit_value
    evaluation.note = (payload.note or "").strip() or None
    evaluation.updated_at = now_utc()
    return evaluation


def _validate_actual_benefit_payload(payload: ApprovalActualBenefitInput | ActualBenefitInput) -> None:
    if payload.before_seconds <= 0:
        raise HTTPException(status_code=400, detail="Trước cải tiến phải lớn hơn 0")
    if payload.after_seconds < 0:
        raise HTTPException(status_code=400, detail="Sau cải tiến không được âm")
    if payload.after_seconds > payload.before_seconds:
        raise HTTPException(status_code=400, detail="Sau cải tiến không được lớn hơn trước cải tiến")
    if payload.quantity < 0:
        raise HTTPException(status_code=400, detail="Số lượng không được âm")
    if payload.labor_second_price < 0:
        raise HTTPException(status_code=400, detail="Đơn giá giây CN không được âm")


def _upsert_dept_actual_benefit_record(
    db: Session,
    *,
    idea: Idea,
    user: User,
    payload: ApprovalActualBenefitInput,
) -> DeptActualBenefitEvaluation:
    if not (has_role(user, "dept_manager") or has_role(user, "sub_dept_manager")):
        raise HTTPException(status_code=403, detail="Chỉ trưởng/phó đơn vị được nhập giá trị làm lợi cấp 1")
    if idea.unit_id != user.unit_id:
        raise HTTPException(status_code=403, detail="Ý tưởng không thuộc đơn vị của bạn")
    if _latest_council_review_row(idea) is not None:
        raise HTTPException(status_code=400, detail="Ban cải tiến đã phê duyệt cấp 2, không thể sửa giá trị làm lợi cấp 1")

    _validate_actual_benefit_payload(payload)
    effective_labor_second_price = _resolve_labor_second_price(db, idea, fallback=payload.labor_second_price)
    improvement_percent = ((payload.before_seconds - payload.after_seconds) / payload.before_seconds) * 100
    benefit_value = (payload.before_seconds - payload.after_seconds) * payload.quantity * effective_labor_second_price

    evaluation = idea.dept_actual_benefit
    if evaluation is None:
        evaluation = DeptActualBenefitEvaluation(idea_id=idea.id, evaluator_id=user.id)
        db.add(evaluation)

    evaluation.evaluator_id = user.id
    evaluation.before_seconds = payload.before_seconds
    evaluation.after_seconds = payload.after_seconds
    evaluation.improvement_percent = improvement_percent
    evaluation.quantity = payload.quantity
    evaluation.labor_second_price = effective_labor_second_price
    evaluation.benefit_value = benefit_value
    evaluation.note = (payload.note or "").strip() or None
    evaluation.updated_at = now_utc()
    return evaluation


def _build_title(idea: Idea) -> str:
    title = (idea.title or "").strip()
    if title:
        return title
    desc = (idea.description or "").strip()
    if not desc:
        return f"Ý tưởng #{idea.id}"
    return desc[:80] + ("..." if len(desc) > 80 else "")


def _get_latest_scores(idea: Idea) -> tuple[Optional[ApprovalScoreView], Optional[ApprovalScoreView], list[ApprovalScoreView]]:
    dept_score: Optional[ApprovalScoreView] = None
    ie_score: Optional[ApprovalScoreView] = None
    ordered = sorted(idea.scores, key=lambda item: item.scored_at or datetime.min, reverse=True)
    formatted = [_format_score(score, idea) for score in ordered]
    for score in ordered:
        role_bucket = _score_bucket(score)
        if role_bucket == "dept" and dept_score is None:
            dept_score = _format_score(score, idea)
        if role_bucket == "ie" and ie_score is None:
            ie_score = _format_score(score, idea)
    return dept_score, ie_score, formatted


def _get_latest_review(idea: Idea) -> tuple[Optional[ApprovalReviewView], list[ApprovalReviewView]]:
    ordered = sorted(idea.reviews, key=lambda item: item.reviewed_at or datetime.min, reverse=True)
    formatted = [_format_review(review) for review in ordered]
    return (formatted[0] if formatted else None), formatted


def _latest_council_result_type(idea: Idea) -> str | None:
    ordered = sorted(idea.reviews, key=lambda item: item.reviewed_at or datetime.min, reverse=True)
    for review in ordered:
        if _normalize_status(review.level) == ReviewLevel.COUNCIL.value:
            return _normalize_ie_result_type(review.council_result_type)
    return None


def _has_dept_approved_review(idea: Idea) -> bool:
    for review in idea.reviews or []:
        if _normalize_status(review.level) == ReviewLevel.DEPT_HEAD.value and _normalize_status(review.action) == ReviewAction.APPROVE.value:
            return True
    return False


def _has_dept_level_score(idea: Idea) -> bool:
    dept_score, _, _ = _get_latest_scores(idea)
    return dept_score is not None


def _is_register_slip_eligible(idea: Idea) -> bool:
    return _has_dept_approved_review(idea) and _latest_council_result_type(idea) in REGISTER_SLIP_ELIGIBLE_IE_TYPES


def _latest_ie_score_row(idea: Idea) -> IdeaScore | None:
    return _latest_score_row_by_bucket(idea, "ie")


def _latest_dept_score_row(idea: Idea) -> IdeaScore | None:
    return _latest_score_row_by_bucket(idea, "dept")


def _latest_score_row_by_bucket(idea: Idea, bucket: str) -> IdeaScore | None:
    ordered = sorted(idea.scores, key=lambda item: item.scored_at or datetime.min, reverse=True)
    for score in ordered:
        if _score_bucket(score) == bucket:
            return score
    return None


def _latest_council_review_row(idea: Idea) -> IdeaReview | None:
    return _latest_review_row_by_level(idea, ReviewLevel.COUNCIL)


def _latest_review_row_by_level(idea: Idea, level: ReviewLevel) -> IdeaReview | None:
    ordered = sorted(idea.reviews, key=lambda item: item.reviewed_at or datetime.min, reverse=True)
    for review in ordered:
        if _normalize_status(review.level) == level.value:
            return review
    return None


def _display_ie_result_type(idea: Idea) -> str | None:
    result_type = _latest_council_result_type(idea)
    if result_type:
        return result_type
    if _normalize_status(idea.status) != IdeaStatus.REJECTED.value:
        return None
    ordered = sorted(idea.reviews, key=lambda item: item.reviewed_at or datetime.min, reverse=True)
    for review in ordered:
        if _normalize_status(review.action) != ReviewAction.REJECT.value:
            continue
        if _normalize_status(review.level) == ReviewLevel.DEPT_HEAD.value:
            return DEPT_REJECTED_DISPLAY
    return None


def _ie_requires_score(result_type: str | None) -> bool:
    return result_type in {
        IE_RESULT_APPROVED_NO_STANDARDIZATION,
        IE_RESULT_APPROVED_STANDARDIZATION,
    }


def _archive_score_before_update(db: Session, score: IdeaScore, edited_by_id: int, revision_note: str | None = None) -> None:
    db.add(
        IdeaScoreRevision(
            score_id=score.id,
            idea_id=score.idea_id,
            edited_by_id=edited_by_id,
            original_scorer_id=score.scorer_id,
            original_scored_at=score.scored_at,
            original_updated_at=score.updated_at,
            k1_type=_normalize_status(score.k1_type),
            k1_score=score.k1_score,
            k1_note=score.k1_note,
            k2_type=_normalize_status(score.k2_type),
            k2_score=score.k2_score,
            k2_selected_codes=score.k2_selected_codes,
            k2_time_frame=score.k2_time_frame,
            k2_note=score.k2_note,
            k3_measure_type=_normalize_status(score.k3_measure_type),
            k3_option_code=score.k3_option_code,
            k3_selected_codes=score.k3_selected_codes,
            k3_score=score.k3_score,
            k3_value=score.k3_value,
            k3_note=score.k3_note,
            total_score=score.total_score,
            is_final=bool(score.is_final),
            revision_note=revision_note,
        )
    )


def _idea_to_item(idea: Idea, can_review: bool) -> ApprovalIdeaItem:
    dept_score, ie_score, _ = _get_latest_scores(idea)
    latest_review, _ = _get_latest_review(idea)
    slip = idea.payment_slip
    ie_result_type = _display_ie_result_type(idea)
    eligible_register_reward = _is_register_slip_eligible(idea)
    default_period = default_report_period(idea)
    effective_period = effective_report_period(idea)
    return ApprovalIdeaItem(
        id=idea.id,
        title=_build_title(idea),
        full_name=idea.full_name,
        employee_code=idea.employee_code,
        unit_id=idea.unit_id,
        unit_name=idea.unit.name if idea.unit else "",
        unit_department=idea.unit.department if idea.unit else None,
        category=_normalize_status(idea.category),
        status=_normalize_status(idea.status),
        description=idea.description,
        description_before=idea.description_before,
        description_after=idea.description_after,
        submitted_at=idea.submitted_at,
        attachments_count=len(idea.attachments),
        rejection_reason=idea.rejection_reason,
        can_review=can_review,
        employee_received=bool(slip and slip.employee_received),
        eligible_register_reward=eligible_register_reward,
        bod_register_approved=bool(idea.bod_register_approved),
        ie_result_type=ie_result_type,
        council_final_score=idea.council_final_score,
        benefit_value=idea.actual_benefit.benefit_value if idea.actual_benefit else None,
        dept_benefit_value=idea.dept_actual_benefit.benefit_value if idea.dept_actual_benefit else None,
        council_is_featured=bool(getattr(idea, "council_is_featured", False)),
        council_reward_multiplier=idea.council_reward_multiplier,
        default_report_year=default_period[0] if default_period else None,
        default_report_quarter=default_period[1] if default_period else None,
        report_year=effective_period[0] if effective_period else None,
        report_quarter=effective_period[1] if effective_period else None,
        report_period_note=idea.report_period_note,
        report_period_verified_at=idea.report_period_verified_at,
        dept_score=dept_score,
        ie_score=ie_score,
        latest_review=latest_review,
    )


def _idea_to_detail(idea: Idea, can_review: bool) -> ApprovalIdeaDetail:
    item = _idea_to_item(idea, can_review)
    _, _, scores = _get_latest_scores(idea)
    _, reviews = _get_latest_review(idea)
    return ApprovalIdeaDetail(
        **item.model_dump(),
        phone_number=idea.phone_number,
        position=idea.position,
        product_code=idea.product_code,
        is_anonymous=idea.is_anonymous,
        attachments=[_format_attachment(attachment) for attachment in idea.attachments],
        reviews=reviews,
        scores=scores,
        actual_benefit=_format_actual_benefit(idea.actual_benefit),
        dept_actual_benefit=_format_actual_benefit(idea.dept_actual_benefit),
    )


def _replication_to_item(replication: StandardizedIdeaReplication, can_review: bool) -> ApprovalReplicationItem:
    source_unit = replication.idea.unit if replication.idea else None
    return ApprovalReplicationItem(
        id=replication.id,
        idea_id=replication.idea_id,
        idea_title=replication.idea_title,
        unit_id=replication.unit_id,
        unit_name=replication.unit.name if replication.unit else "",
        unit_department=replication.unit.department if replication.unit else None,
        source_unit_name=source_unit.name if source_unit else "",
        description=replication.description,
        apply_date=datetime.combine(replication.apply_date, datetime.min.time()),
        approve=bool(replication.approve),
        can_review=can_review and not bool(replication.approve),
        created_at=replication.created_at or now_utc(),
    )


def _assert_review_permission(user: User, idea: Idea) -> None:
    scope = _scope_kind(user)
    if scope == "anonymous":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bạn không có quyền phê duyệt")
    if scope == "unit_represent":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="unit_represent không có quyền phê duyệt")
    if scope in {"dept", "unit_represent"} and idea.unit_id != user.unit_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ý tưởng không thuộc đơn vị của bạn")
    if not _can_review(user, idea):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Ý tưởng chưa ở bước duyệt của bạn")


def _load_scoped_ideas(db: Session, user: User, status_filter: Optional[str], requested_role: str | None = None) -> list[Idea]:
    query = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .order_by(Idea.submitted_at.desc(), Idea.id.desc())
    )

    if has_role(user, "admin"):
        pass
    elif not any(
        has_role(user, role)
        for role in ["dept_manager", "sub_dept_manager", "unit_represent", "ie_manager", "digital_manager", "bod_manager"]
    ):
        return []

    if status_filter:
        query = query.filter(Idea.status == status_filter)
    items = query.all()
    return [idea for idea in items if _is_visible_to_requested_role(user, idea, requested_role)]


def _build_metrics(scope: str, items: list[Idea]) -> ApprovalMetrics:
    statuses = [_normalize_status(item.status) for item in items]
    total = len(statuses)
    if scope in {"dept", "unit_represent"}:
        approved = sum(
            status
            in {
                IdeaStatus.DEPT_APPROVED.value,
                IdeaStatus.COUNCIL_REVIEW.value,
                IdeaStatus.LEADERSHIP_REVIEW.value,
                IdeaStatus.APPROVED.value,
                IdeaStatus.REWARDED.value,
            }
            for status in statuses
        )
        pending = sum(status in {IdeaStatus.SUBMITTED.value, IdeaStatus.UNDER_REVIEW.value} for status in statuses)
    elif scope == "ie":
        approved = sum(status in {IdeaStatus.LEADERSHIP_REVIEW.value, IdeaStatus.APPROVED.value, IdeaStatus.REWARDED.value} for status in statuses)
        pending = sum(status in {IdeaStatus.DEPT_APPROVED.value, IdeaStatus.COUNCIL_REVIEW.value} for status in statuses)
    elif scope == "bod":
        approved = sum(status in {IdeaStatus.APPROVED.value, IdeaStatus.REWARDED.value} for status in statuses)
        pending = sum(status == IdeaStatus.LEADERSHIP_REVIEW.value for status in statuses)
    else:
        approved = sum(status in {IdeaStatus.APPROVED.value, IdeaStatus.REWARDED.value} for status in statuses)
        pending = sum(
            status
            in {
                IdeaStatus.SUBMITTED.value,
                IdeaStatus.UNDER_REVIEW.value,
                IdeaStatus.DEPT_APPROVED.value,
                IdeaStatus.COUNCIL_REVIEW.value,
                IdeaStatus.LEADERSHIP_REVIEW.value,
            }
            for status in statuses
        )
    rejected = sum(status == IdeaStatus.REJECTED.value for status in statuses)
    return ApprovalMetrics(total=total, approved=approved, pending=pending, rejected=rejected)


def _build_replication_metrics(items: list[StandardizedIdeaReplication]) -> ApprovalMetrics:
    total = len(items)
    approved = sum(1 for item in items if item.approve)
    pending = total - approved
    return ApprovalMetrics(total=total, approved=approved, pending=pending, rejected=0)


def _build_my_idea_metrics(items: list[Idea]) -> ApprovalMetrics:
    statuses = [_normalize_status(item.status) for item in items]
    total = len(statuses)
    approved = sum(status in {IdeaStatus.APPROVED.value, IdeaStatus.REWARDED.value} for status in statuses)
    pending = sum(
        status
        in {
            IdeaStatus.SUBMITTED.value,
            IdeaStatus.UNDER_REVIEW.value,
            IdeaStatus.DEPT_APPROVED.value,
            IdeaStatus.COUNCIL_REVIEW.value,
            IdeaStatus.LEADERSHIP_REVIEW.value,
        }
        for status in statuses
    )
    rejected = sum(status == IdeaStatus.REJECTED.value for status in statuses)
    return ApprovalMetrics(total=total, approved=approved, pending=pending, rejected=rejected)


@router.get("/pending", response_model=ApprovalQueueResponse, tags=["dashboard"])
async def get_pending_reviews(
    employee_code: str = Query(...),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    role: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    user = _require_user(db, employee_code)
    scope = _score_role_bucket(role or "") or _scope_kind(user)
    ideas = _load_scoped_ideas(db, user, status_filter, role)
    items = [_idea_to_item(idea, _can_review(user, idea)) for idea in ideas]
    return ApprovalQueueResponse(
        role=_role_name(user),
        unit_id=user.unit_id,
        unit_name=user.unit.name if user.unit else None,
        metrics=_build_metrics(scope, ideas),
        items=items,
    )


@router.get("/mine", response_model=ApprovalQueueResponse, tags=["dashboard"])
async def get_my_ideas(
    employee_code: str = Query(...),
    db: Session = Depends(get_db),
):
    code = _normalize_employee_code(employee_code)
    if not code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Thiếu employee_code")
    user = _find_user_by_employee_code(db, code)
    ideas = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.status != IdeaStatus.DRAFT)
        .order_by(Idea.submitted_at.desc(), Idea.id.desc())
        .all()
    )
    matched = [idea for idea in ideas if _idea_contains_employee_code(idea, code)]
    items = [_idea_to_item(idea, False) for idea in matched]
    return ApprovalQueueResponse(
        role=_role_name(user) if user else "employee",
        unit_id=user.unit_id if user else None,
        unit_name=user.unit.name if user and user.unit else None,
        metrics=_build_my_idea_metrics(matched),
        items=items,
    )


@router.get("/replications/pending", response_model=ApprovalReplicationQueueResponse)
async def get_pending_replications(
    employee_code: str = Query(...),
    db: Session = Depends(get_db),
):
    user = _require_user(db, employee_code)
    if not (has_role(user, "ie_manager") or has_role(user, "digital_manager") or has_role(user, "admin")):
        raise HTTPException(status_code=403, detail="Chỉ Ban cải tiến hoặc admin được duyệt nhân rộng ý tưởng")

    replications = (
        db.query(StandardizedIdeaReplication)
        .options(
            joinedload(StandardizedIdeaReplication.unit),
            joinedload(StandardizedIdeaReplication.idea).joinedload(Idea.unit),
        )
        .order_by(StandardizedIdeaReplication.created_at.desc(), StandardizedIdeaReplication.id.desc())
        .all()
    )
    items = [_replication_to_item(item, True) for item in replications]
    return ApprovalReplicationQueueResponse(
        role=_role_name(user),
        unit_id=user.unit_id,
        unit_name=user.unit.name if user.unit else None,
        metrics=_build_replication_metrics(replications),
        items=items,
    )


@router.get("/{idea_id}/detail", response_model=ApprovalIdeaDetail)
async def get_review_detail(idea_id: int, employee_code: str = Query(...), db: Session = Depends(get_db)):
    user = _require_user(db, employee_code)
    idea = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea_id)
        .first()
    )
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea không tồn tại")

    scope = _scope_kind(user)
    if scope in {"dept", "unit_represent"} and idea.unit_id != user.unit_id:
        raise HTTPException(status_code=403, detail="Bạn không được xem ý tưởng này")
    if scope == "anonymous":
        raise HTTPException(status_code=403, detail="Bạn không có quyền xem phê duyệt")

    if not idea.attachments:
        created = sync_idea_attachments_from_drive(db, idea.id)
        if created:
            idea = (
                db.query(Idea)
                .options(
                    joinedload(Idea.unit),
                    joinedload(Idea.attachments),
                    joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
                    joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
                    joinedload(Idea.scores).joinedload(IdeaScore.scorer),
                    joinedload(Idea.payment_slip),
                )
                .filter(Idea.id == idea_id)
                .first()
            )

    return _idea_to_detail(idea, _can_review(user, idea))


@router.post("/submit", response_model=ApprovalIdeaDetail)
async def submit_review(payload: ApprovalSubmitRequest, db: Session = Depends(get_db)):
    user = _require_user(db, payload.employee_code)
    idea = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == payload.idea_id)
        .first()
    )
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea không tồn tại")

    _assert_review_permission(user, idea)

    action = payload.action
    comment = (payload.comment or "").strip() or None
    scope = _scope_kind(user, idea)
    ie_result_type = _normalize_ie_result_type(payload.ie_result_type)
    if action == ReviewAction.REJECT and not comment:
        raise HTTPException(status_code=400, detail="Không duyệt phải nhập lý do")
    if scope == "ie":
        if ie_result_type not in IE_RESULT_TYPES:
            raise HTTPException(status_code=400, detail="IE phải chọn kết luận xét duyệt cấp 2")
        action = ReviewAction.REJECT if ie_result_type == IE_RESULT_BCT_REJECTED else ReviewAction.APPROVE
    recommend_unit_reward = bool(payload.recommend_unit_reward) if scope == "ie" and ie_result_type == IE_RESULT_UNIT_REVIEW else False
    requires_score = (
        action == ReviewAction.APPROVE
        and scope == "dept"
    ) or (
        action == ReviewAction.APPROVE
        and scope == "ie"
        and ie_result_type in {IE_RESULT_APPROVED_NO_STANDARDIZATION, IE_RESULT_APPROVED_STANDARDIZATION}
    )
    if requires_score and payload.score is None:
        raise HTTPException(status_code=400, detail="Phê duyệt ở cấp này phải chấm điểm")

    if action == ReviewAction.APPROVE and payload.score is not None and (
        scope == "dept"
        or (scope == "ie" and ie_result_type in {IE_RESULT_APPROVED_NO_STANDARDIZATION, IE_RESULT_APPROVED_STANDARDIZATION})
    ):
        score_values = _calculate_score(db, payload.score)
        existing_score = _latest_score_row_by_bucket(idea, scope)
        if existing_score is not None:
            _archive_score_before_update(db, existing_score, user.id, revision_note=comment)
            for field, value in score_values.items():
                setattr(existing_score, field, value)
            existing_score.scorer_id = user.id
            existing_score.is_final = scope == "ie"
            existing_score.scored_at = now_utc()
        else:
            db.add(
                IdeaScore(
                    idea_id=idea.id,
                    scorer_id=user.id,
                    is_final=scope == "ie",
                    **score_values,
                )
            )
    if action == ReviewAction.APPROVE and payload.actual_benefit is not None:
        if scope == "dept":
            _upsert_dept_actual_benefit_record(db, idea=idea, user=user, payload=payload.actual_benefit)
        else:
            _upsert_actual_benefit_record(db, idea=idea, user=user, payload=payload.actual_benefit)

    review_level = _review_level(user, idea)
    if review_level is None:
        raise HTTPException(status_code=400, detail="Không xác định được cấp duyệt hiện tại")

    db.add(
        IdeaReview(
            idea_id=idea.id,
            reviewer_id=user.id,
            level=review_level,
            action=action,
            comment=comment,
            recommend_unit_reward=recommend_unit_reward,
            council_result_type=ie_result_type if scope == "ie" else None,
            reviewed_at=now_utc(),
        )
    )

    if scope == "ie":
        next_status = IdeaStatus.REJECTED if ie_result_type == IE_RESULT_BCT_REJECTED else IdeaStatus.LEADERSHIP_REVIEW
    else:
        next_status = _next_status(scope, action)
    idea.status = next_status
    idea.reviewed_at = now_utc()
    if scope == "ie":
        idea.eligible_register_reward = ie_result_type in {
            *REGISTER_SLIP_ELIGIBLE_IE_TYPES,
        }
    if next_status == IdeaStatus.REJECTED:
        idea.rejected_at = now_utc()
        idea.rejection_reason = comment
    else:
        idea.rejection_reason = None
        if next_status == IdeaStatus.APPROVED:
            idea.approved_at = now_utc()

    db.commit()

    refreshed = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea.id)
        .first()
    )

    if refreshed is not None:
        if scope == "dept" and action == ReviewAction.APPROVE:
            send_approval_stage_email(db, refreshed, "ie_review")
        elif scope == "ie":
            send_approval_stage_email(db, refreshed, "ie_result_notice")
            if action == ReviewAction.APPROVE:
                send_approval_stage_email(db, refreshed, "bod_review")
        elif scope == "bod" and action == ReviewAction.APPROVE:
            send_approval_stage_email(db, refreshed, "approved_notice")

    return _idea_to_detail(refreshed, _can_review(user, refreshed))


@router.post("/{idea_id}/register-slip-approval", response_model=ApprovalIdeaDetail)
async def approve_register_slip(idea_id: int, payload: BodRegisterApprovalRequest, db: Session = Depends(get_db)):
    user = _require_user(db, payload.employee_code)
    if _scope_kind(user) != "bod":
        raise HTTPException(status_code=403, detail="Chỉ lãnh đạo hoặc admin được duyệt phiếu nhận tiền")

    idea = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea_id)
        .first()
    )
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea không tồn tại")

    result_type = _latest_council_result_type(idea)
    if result_type not in REGISTER_SLIP_ELIGIBLE_IE_TYPES:
        raise HTTPException(status_code=400, detail="Phiếu này không thuộc diện duyệt phiếu nhận tiền")
    if not _is_register_slip_eligible(idea):
        raise HTTPException(status_code=400, detail="Phiếu chưa đủ điều kiện nhận tiền đăng ký")

    if idea.bod_register_approved:
        raise HTTPException(status_code=400, detail="Phiếu này đã được duyệt cấp 3")

    idea.bod_register_approved = True
    idea.bod_register_approved_at = now_utc()
    idea.bod_register_approved_by_id = user.id
    if _normalize_status(idea.status) != IdeaStatus.REWARDED.value:
        idea.status = IdeaStatus.APPROVED
    if idea.approved_at is None:
        idea.approved_at = idea.bod_register_approved_at
    idea.reviewed_at = idea.bod_register_approved_at
    slip = _get_or_create_payment_slip(db, idea)
    _assign_register_reward_code(db, slip, idea.bod_register_approved_at)
    db.add(
        IdeaReview(
            idea_id=idea.id,
            reviewer_id=user.id,
            level=ReviewLevel.LEADERSHIP,
            action=ReviewAction.APPROVE,
            comment="Duyệt phiếu nhận tiền đăng ký",
            recommend_unit_reward=False,
            reviewed_at=now_utc(),
        )
    )
    db.commit()

    refreshed = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea.id)
        .first()
    )
    if refreshed is not None:
        send_approval_stage_email(db, refreshed, "register_slip_approved_notice")
    return _idea_to_detail(refreshed, _can_review(user, refreshed))


@router.put("/{idea_id}/dept-score", response_model=ApprovalIdeaDetail)
async def update_dept_score(idea_id: int, payload: DeptScoreEditRequest, db: Session = Depends(get_db)):
    user = _require_user(db, payload.employee_code)
    if not (has_role(user, "dept_manager") or has_role(user, "sub_dept_manager")):
        raise HTTPException(status_code=403, detail="Chỉ trưởng/phó đơn vị được sửa điểm cấp 1")

    idea = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea_id)
        .first()
    )
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea không tồn tại")
    if idea.unit_id != user.unit_id:
        raise HTTPException(status_code=403, detail="Ý tưởng không thuộc đơn vị của bạn")
    if _latest_council_review_row(idea) is not None:
        raise HTTPException(status_code=400, detail="Ban cải tiến đã phê duyệt cấp 2, không thể sửa điểm cấp 1")

    status_value = _normalize_status(idea.status)
    if status_value not in {IdeaStatus.DEPT_APPROVED.value, IdeaStatus.COUNCIL_REVIEW.value}:
        raise HTTPException(status_code=400, detail="Chỉ được sửa điểm cấp 1 sau khi đơn vị đã duyệt và trước cấp 2 phê duyệt")

    latest_score = _latest_dept_score_row(idea)
    if latest_score is None:
        raise HTTPException(status_code=400, detail="Ý tưởng này chưa có điểm cấp 1 để chỉnh sửa")

    comment = (payload.comment or "").strip() or None
    _archive_score_before_update(db, latest_score, user.id, revision_note=comment)
    score_values = _calculate_score(db, payload.score)
    for field, value in score_values.items():
        setattr(latest_score, field, value)
    latest_score.scorer_id = user.id
    latest_score.is_final = False
    latest_score.scored_at = now_utc()

    latest_dept_review = _latest_review_row_by_level(idea, ReviewLevel.DEPT_HEAD)
    if latest_dept_review is not None:
        latest_dept_review.comment = comment if comment is not None else latest_dept_review.comment
        latest_dept_review.reviewed_at = now_utc()

    if payload.actual_benefit is not None:
        _upsert_dept_actual_benefit_record(db, idea=idea, user=user, payload=payload.actual_benefit)

    idea.reviewed_at = now_utc()
    db.commit()

    refreshed = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea.id)
        .first()
    )
    return _idea_to_detail(refreshed, _can_review(user, refreshed))


@router.put("/{idea_id}/ie-score", response_model=ApprovalIdeaDetail)
async def update_ie_score(idea_id: int, payload: IeScoreEditRequest, db: Session = Depends(get_db)):
    user = _require_user(db, payload.employee_code)
    if not (has_role(user, "ie_manager") or has_role(user, "digital_manager") or has_role(user, "admin")):
        raise HTTPException(status_code=403, detail="Chỉ Ban cải tiến hoặc admin được sửa nội dung chấm điểm")

    idea = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea_id)
        .first()
    )
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea không tồn tại")

    latest_score = _latest_ie_score_row(idea)
    if latest_score is None:
        raise HTTPException(status_code=400, detail="Ý tưởng này chưa có điểm Ban cải tiến để chỉnh sửa")

    _archive_score_before_update(
        db,
        latest_score,
        user.id,
        revision_note=(payload.comment or "").strip() or None,
    )
    score_values = _calculate_score(db, payload.score)
    for field, value in score_values.items():
        setattr(latest_score, field, value)
    latest_score.scorer_id = user.id
    latest_score.is_final = True
    latest_score.scored_at = now_utc()

    latest_review = _latest_council_review_row(idea)
    if latest_review is not None:
        latest_review.comment = (payload.comment or "").strip() or latest_review.comment
        latest_review.reviewed_at = now_utc()

    if payload.actual_benefit is not None:
        _upsert_actual_benefit_record(db, idea=idea, user=user, payload=payload.actual_benefit)

    db.commit()

    refreshed = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea.id)
        .first()
    )
    return _idea_to_detail(refreshed, _can_review(user, refreshed))


@router.put("/{idea_id}/ie-review", response_model=ApprovalIdeaDetail)
async def update_ie_review(idea_id: int, payload: IeReviewEditRequest, db: Session = Depends(get_db)):
    user = _require_user(db, payload.employee_code)
    if _scope_kind(user) not in {"ie", "admin"}:
        raise HTTPException(status_code=403, detail="Chỉ Ban cải tiến hoặc admin được sửa lại duyệt cấp 2")

    idea = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea_id)
        .first()
    )
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea không tồn tại")

    # Ban cải tiến / Số hoá / admin được sửa lại cấp 2 kể cả khi cấp 3 (BGĐ) hoặc Hội đồng đã duyệt.
    current_status = _normalize_status(idea.status)
    if current_status not in {
        IdeaStatus.REJECTED.value,
        IdeaStatus.LEADERSHIP_REVIEW.value,
        IdeaStatus.APPROVED.value,
        IdeaStatus.REWARDED.value,
    }:
        raise HTTPException(status_code=400, detail="Ý tưởng chưa ở trạng thái cho phép sửa lại duyệt cấp 2")

    latest_review = _latest_council_review_row(idea)
    if latest_review is None:
        raise HTTPException(status_code=400, detail="Ý tưởng này chưa có kết luận cấp 2 để chỉnh sửa")

    ie_result_type = _normalize_ie_result_type(payload.ie_result_type)
    if ie_result_type not in IE_RESULT_TYPES:
        raise HTTPException(status_code=400, detail="IE phải chọn kết luận xét duyệt cấp 2 hợp lệ")

    comment = (payload.comment or "").strip() or None
    if ie_result_type == IE_RESULT_BCT_REJECTED and not comment:
        raise HTTPException(status_code=400, detail="BCT không duyệt phải nhập lý do")

    latest_score = _latest_ie_score_row(idea)
    requires_score = _ie_requires_score(ie_result_type)
    if requires_score and payload.score is None and latest_score is None:
        raise HTTPException(status_code=400, detail="Kết luận Đạt phải chấm điểm Ban cải tiến")

    if requires_score and payload.score is not None:
        score_values = _calculate_score(db, payload.score)
        if latest_score is not None:
            _archive_score_before_update(
                db,
                latest_score,
                user.id,
                revision_note=comment,
            )
            for field, value in score_values.items():
                setattr(latest_score, field, value)
            latest_score.scorer_id = user.id
            latest_score.is_final = True
            latest_score.scored_at = now_utc()
        else:
            db.add(
                IdeaScore(
                    idea_id=idea.id,
                    scorer_id=user.id,
                    is_final=True,
                    **score_values,
                )
            )

    latest_review.action = ReviewAction.REJECT if ie_result_type == IE_RESULT_BCT_REJECTED else ReviewAction.APPROVE
    latest_review.comment = comment
    latest_review.recommend_unit_reward = bool(payload.recommend_unit_reward) if ie_result_type == IE_RESULT_UNIT_REVIEW else False
    latest_review.council_result_type = ie_result_type
    latest_review.reviewed_at = now_utc()

    already_decided_upstream = idea.council_final_score is not None or bool(idea.bod_register_approved)
    if ie_result_type == IE_RESULT_BCT_REJECTED:
        next_status = IdeaStatus.REJECTED
    elif current_status in {IdeaStatus.APPROVED.value, IdeaStatus.REWARDED.value}:
        # Giữ nguyên kết quả cấp 3 / Hội đồng, không đẩy ngược về "Chờ lãnh đạo duyệt".
        next_status = IdeaStatus(current_status)
    elif current_status == IdeaStatus.REJECTED.value and already_decided_upstream:
        # Trước đó đã được cấp 3 / Hội đồng duyệt rồi mới bị sửa thành không duyệt: khôi phục lại.
        next_status = IdeaStatus.APPROVED
    else:
        next_status = IdeaStatus.LEADERSHIP_REVIEW
    idea.status = next_status
    idea.reviewed_at = now_utc()
    idea.eligible_register_reward = ie_result_type in REGISTER_SLIP_ELIGIBLE_IE_TYPES

    if next_status == IdeaStatus.REJECTED:
        idea.rejected_at = now_utc()
        idea.rejection_reason = comment
        idea.approved_at = None
    else:
        if next_status == IdeaStatus.APPROVED and idea.approved_at is None:
            idea.approved_at = now_utc()
        idea.rejection_reason = None
        idea.rejected_at = None

    if payload.actual_benefit is not None:
        _upsert_actual_benefit_record(db, idea=idea, user=user, payload=payload.actual_benefit)

    db.commit()

    refreshed = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea.id)
        .first()
    )

    if refreshed is not None:
        send_approval_stage_email(db, refreshed, "ie_result_notice")
        if ie_result_type in COUNCIL_FINAL_ELIGIBLE_IE_TYPES:
            send_approval_stage_email(db, refreshed, "bod_review")

    return _idea_to_detail(refreshed, _can_review(user, refreshed))


@router.post("/replications/{replication_id}/approve", response_model=ApprovalReplicationItem)
async def approve_replication(replication_id: int, payload: ReplicationApprovalRequest, db: Session = Depends(get_db)):
    user = _require_user(db, payload.employee_code)
    if _scope_kind(user) not in {"ie", "admin"}:
        raise HTTPException(status_code=403, detail="Chỉ Ban cải tiến hoặc admin được duyệt nhân rộng ý tưởng")

    replication = (
        db.query(StandardizedIdeaReplication)
        .options(
            joinedload(StandardizedIdeaReplication.unit),
            joinedload(StandardizedIdeaReplication.idea).joinedload(Idea.unit),
        )
        .filter(StandardizedIdeaReplication.id == replication_id)
        .first()
    )
    if replication is None:
        raise HTTPException(status_code=404, detail="Bản ghi nhân rộng không tồn tại")

    replication.approve = True
    replication.updated_at = now_utc()
    db.commit()
    db.refresh(replication)

    refreshed = (
        db.query(StandardizedIdeaReplication)
        .options(
            joinedload(StandardizedIdeaReplication.unit),
            joinedload(StandardizedIdeaReplication.idea).joinedload(Idea.unit),
        )
        .filter(StandardizedIdeaReplication.id == replication_id)
        .first()
    )
    return _replication_to_item(refreshed, True)


@router.post("/{idea_id}/council-final-score", response_model=ApprovalIdeaDetail)
async def submit_council_final_score(idea_id: int, payload: CouncilFinalScoreRequest, db: Session = Depends(get_db)):
    user = _require_user(db, payload.employee_code)
    if _scope_kind(user) not in {"bod", "ie", "admin"}:
        raise HTTPException(status_code=403, detail="Chỉ Ban cải tiến, lãnh đạo hoặc admin được chốt điểm hội đồng")

    idea = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea_id)
        .first()
    )
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea không tồn tại")

    result_type = _latest_council_result_type(idea)
    if result_type not in COUNCIL_FINAL_ELIGIBLE_IE_TYPES:
        raise HTTPException(status_code=400, detail="Chỉ ý tưởng đưa lên Hội đồng mới được chốt điểm cuối")

    if payload.is_featured and payload.reward_multiplier is None:
        raise HTTPException(status_code=400, detail="Ý tưởng nổi trội phải nhập hệ số nhân thưởng")
    if not payload.is_featured:
        payload.reward_multiplier = None

    idea.council_final_score = int(payload.total_score)
    idea.council_final_scored_at = now_utc()
    idea.council_final_scored_by_id = user.id
    idea.council_final_note = (payload.comment or "").strip() or None
    idea.council_is_featured = bool(payload.is_featured)
    idea.council_reward_multiplier = float(payload.reward_multiplier) if payload.reward_multiplier is not None else None
    if _normalize_status(idea.status) != IdeaStatus.REWARDED.value:
        idea.status = IdeaStatus.APPROVED
    if idea.approved_at is None:
        idea.approved_at = now_utc()
    db.add(
        IdeaReview(
            idea_id=idea.id,
            reviewer_id=user.id,
            level=ReviewLevel.LEADERSHIP,
            action=ReviewAction.APPROVE,
            comment=(payload.comment or "").strip() or f"Chốt điểm Hội đồng: {int(payload.total_score)}",
            recommend_unit_reward=False,
            reviewed_at=now_utc(),
        )
    )
    db.commit()

    refreshed = (
        db.query(Idea)
        .options(
            joinedload(Idea.unit),
            joinedload(Idea.attachments),
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.reviews).joinedload(IdeaReview.reviewer),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
            joinedload(Idea.payment_slip),
        )
        .filter(Idea.id == idea.id)
        .first()
    )
    return _idea_to_detail(refreshed, _can_review(user, refreshed))


@router.post("/{idea_id}/actual-benefit", response_model=ActualBenefitView)
async def upsert_actual_benefit(idea_id: int, payload: ActualBenefitInput, db: Session = Depends(get_db)):
    user = _require_user(db, payload.employee_code)
    if _scope_kind(user) not in {"ie", "admin"}:
        raise HTTPException(status_code=403, detail="Chỉ IE hoặc admin được đánh giá giá trị làm lợi thực tế")

    idea = (
        db.query(Idea)
        .options(
            joinedload(Idea.actual_benefit).joinedload(ActualBenefitEvaluation.evaluator),
            joinedload(Idea.scores).joinedload(IdeaScore.scorer),
        )
        .filter(Idea.id == idea_id)
        .first()
    )
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea không tồn tại")

    status_value = _normalize_status(idea.status)
    if status_value not in {
        IdeaStatus.DEPT_APPROVED.value,
        IdeaStatus.COUNCIL_REVIEW.value,
        IdeaStatus.LEADERSHIP_REVIEW.value,
        IdeaStatus.APPROVED.value,
        IdeaStatus.REWARDED.value,
    }:
        raise HTTPException(status_code=400, detail="Chỉ đánh giá sau khi IE đã xác nhận đạt")
    if not (_scope_kind(user) == "ie" or _has_measurable_ie_score(idea)):
        raise HTTPException(status_code=400, detail="Chỉ áp dụng cho ý tưởng IE đánh giá là đo lường được")
    if payload.before_seconds <= 0:
        raise HTTPException(status_code=400, detail="Trước cải tiến phải lớn hơn 0")
    if payload.after_seconds < 0:
        raise HTTPException(status_code=400, detail="Sau cải tiến không được âm")
    if payload.after_seconds > payload.before_seconds:
        raise HTTPException(status_code=400, detail="Sau cải tiến không được lớn hơn trước cải tiến")
    if payload.quantity < 0:
        raise HTTPException(status_code=400, detail="Số lượng không được âm")
    if payload.labor_second_price < 0:
        raise HTTPException(status_code=400, detail="Đơn giá giây CN không được âm")

    effective_labor_second_price = _resolve_labor_second_price(db, idea, fallback=payload.labor_second_price)
    improvement_percent = ((payload.before_seconds - payload.after_seconds) / payload.before_seconds) * 100
    benefit_value = (payload.before_seconds - payload.after_seconds) * payload.quantity * effective_labor_second_price

    evaluation = idea.actual_benefit
    if evaluation is None:
        evaluation = ActualBenefitEvaluation(idea_id=idea.id, evaluator_id=user.id)
        db.add(evaluation)

    evaluation.evaluator_id = user.id
    evaluation.before_seconds = payload.before_seconds
    evaluation.after_seconds = payload.after_seconds
    evaluation.improvement_percent = improvement_percent
    evaluation.quantity = payload.quantity
    evaluation.labor_second_price = effective_labor_second_price
    evaluation.benefit_value = benefit_value
    evaluation.note = (payload.note or "").strip() or None
    evaluation.updated_at = now_utc()

    db.commit()
    db.refresh(evaluation)
    evaluation.evaluator = user
    return _format_actual_benefit(evaluation)


@router.get("/{idea_id}/history", response_model=ReviewHistoryResponse)
async def get_review_history(idea_id: int, db: Session = Depends(get_db)):
    reviews = db.query(IdeaReview).filter(IdeaReview.idea_id == idea_id).order_by(IdeaReview.reviewed_at.desc()).all()
    level_map = {}
    for review in reviews:
        key = _normalize_status(review.level)
        if key not in level_map:
            level_map[key] = review
    return ReviewHistoryResponse(
        technical=level_map.get(ReviewLevel.TECHNICAL.value),
        dept_head=level_map.get(ReviewLevel.DEPT_HEAD.value),
        council=level_map.get(ReviewLevel.COUNCIL.value),
        leadership=level_map.get(ReviewLevel.LEADERSHIP.value),
    )
