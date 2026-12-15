import logging

from app.models import Campaign, EmailLog, ReplyLog, db
from app.services.activity_service import log_activity
from app.services.llm_service import LLMService, is_llm_configured
from app.services.settings_service import get_int_setting

logger = logging.getLogger(__name__)


def run_ab_optimization(min_sends: int | None = None) -> dict:
    """
    Analyze Step-1 A/B subject performance for active campaigns and lock onto winning
    variants + angles once sufficient send volume is reached.
    """
    threshold = (
        min_sends
        if min_sends is not None
        else max(10, get_int_setting("ab_optimizer_min_sends", 200))
    )

    campaigns = Campaign.query.filter_by(status="active").all()
    results: list[dict] = []

    for campaign in campaigns:
        sent_logs = EmailLog.query.filter_by(
            campaign_id=campaign.id, step_number=1, status="sent"
        ).all()
        a_sent = sum(1 for lg in sent_logs if lg.ab_variant == "A")
        b_sent = sum(1 for lg in sent_logs if lg.ab_variant == "B")
        total_sent = a_sent + b_sent

        if total_sent < threshold:
            results.append(
                {
                    "campaign_id": campaign.id,
                    "updated": False,
                    "reason": f"insufficient_sends ({total_sent}/{threshold})",
                }
            )
            continue

        lead_variant: dict[int, tuple[str, str]] = {}
        for lg in sent_logs:
            lead_variant[lg.lead_id] = (lg.ab_variant, lg.active_subject())

        pos_replies = ReplyLog.query.filter(
            ReplyLog.campaign_id == campaign.id,
            ReplyLog.is_opt_out.is_(False),
        ).all()

        a_replies = 0
        b_replies = 0
        a_subjects: list[str] = []
        b_subjects: list[str] = []
        for rep in pos_replies:
            if rep.lead_id not in lead_variant:
                continue
            var, subj = lead_variant[rep.lead_id]
            if var == "A":
                a_replies += 1
                if subj:
                    a_subjects.append(subj)
            elif var == "B":
                b_replies += 1
                if subj:
                    b_subjects.append(subj)

        a_rate = (a_replies / a_sent) if a_sent else 0.0
        b_rate = (b_replies / b_sent) if b_sent else 0.0

        if a_replies == 0 and b_replies == 0:
            results.append(
                {
                    "campaign_id": campaign.id,
                    "updated": False,
                    "reason": "no_positive_replies_yet",
                }
            )
            continue

        winner = "A" if a_rate >= b_rate else "B"
        winning_subjects = (a_subjects if winner == "A" else b_subjects)[:8]
        angle = (
            f"Mimic winning Variant {winner} subjects like: "
            + "; ".join(winning_subjects[:3])
        )[:300]

        if is_llm_configured() and winning_subjects:
            try:
                res = LLMService.generate_json(
                    "Summarize what cold-email subject line pattern got the highest replies in one crisp sentence. Return JSON {\"winning_angle\": \"...\"}.",
                    f"Campaign: {campaign.name}\nWinning Variant {winner} ({a_replies}/{a_sent} A vs {b_replies}/{b_sent} B)\nWinning subjects:\n"
                    + "\n".join(f"- {s}" for s in winning_subjects),
                    temperature=0.3,
                )
                ai_angle = (res.get("winning_angle") or "").strip()
                if ai_angle:
                    angle = ai_angle[:300]
            except Exception as exc:
                logger.debug("A/B optimizer angle summarization skipped: %s", exc)

        campaign.winning_ab_variant = winner
        campaign.ab_winning_angle = angle
        db.session.commit()

        log_activity(
            "email",
            f"A/B Optimizer ({campaign.name}): Variant {winner} won "
            f"(A: {a_replies}/{a_sent}={a_rate:.1%}, B: {b_replies}/{b_sent}={b_rate:.1%}). "
            f"Shifting new leads 80/20 to {winner}.",
            "success",
        )
        results.append(
            {
                "campaign_id": campaign.id,
                "updated": True,
                "winner": winner,
                "a_rate": round(a_rate * 100, 2),
                "b_rate": round(b_rate * 100, 2),
                "angle": angle,
            }
        )

    return {"campaigns_evaluated": len(campaigns), "results": results}
