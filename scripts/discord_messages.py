"""Discord notification embeds and the portal link button.

Pure functions: no network and no database. Service names are chosen by
members, so every name is escaped before it is placed in a message and cannot
turn into a link, mention or formatting inside someone's DM.
"""
from datetime import datetime
import re
from urllib.parse import urlsplit

from platform_discord import notice_text

BLUE, GREEN, AMBER, ORANGE, RED, GRAY = 0x3B82F6, 0x22C55E, 0xF59E0B, 0xF97316, 0xEF4444, 0x6B7280
FOOTER = "Gnuvil AI Lab"

STYLE = {
    "reservation_early": ("🟢", GREEN),
    "reserved": ("📅", BLUE), "reservation_upcoming": ("⏰", ORANGE), "reservation_delayed": ("⚠️", AMBER),
    "reservation_cancelled": ("📅", GRAY), "reservation_failed": ("❌", RED),
    "queued": ("⏳", BLUE), "starting": ("🚀", AMBER), "ready": ("✅", GREEN), "expiring": ("⏰", ORANGE),
    "idle_warning": ("⚠️", AMBER), "idle_final_warning": ("🚨", RED),
    "extended": ("➕", GREEN), "expired": ("⌛", GRAY), "completed": ("🏁", GRAY), "failed": ("❌", RED),
    "blocked": ("⛔", RED), "recovery_required": ("🛠️", RED), "test": ("🔔", BLUE),
    "registration_approved": ("✅", GREEN), "registration_rejected": ("❌", RED),
    "revision_approved": ("✅", GREEN), "revision_rejected": ("❌", RED),
    "deletion_approved": ("✅", GREEN), "deletion_rejected": ("❌", RED),
}
ADVICE = {
    "queued": "차례가 되면 자동으로 시작하고, 시작할 때 다시 알려 드립니다.",
    "starting": "서비스를 준비하는 중입니다. 준비가 끝나면 바로가기 버튼과 함께 알려 드립니다.",
    "ready": "지금 사용할 수 있습니다. 종료 시각 전에 작업을 마치거나 연장해 주세요.",
    "expired": "작업이 안전하게 종료되면 GPU가 다음 회원에게 넘어갑니다.",
    "completed": "GPU가 반환되었습니다.",
    "failed": "포털의 GPU 작업 이력에서 사유를 확인해 주세요.",
    "blocked": "포털에서 상태를 확인해 주세요. 운영진이 확인할 때까지 대기열이 진행되지 않을 수 있습니다.",
    "recovery_required": "GPU가 안전하게 비었는지 확인될 때까지 다음 작업이 시작되지 않습니다.",
    "test": "Discord 알림이 정상적으로 연결되었습니다.",
}
SERVICE_ADVICE = "포털의 내 서비스에서 결과를 확인해 주세요."
MARKDOWN = re.compile(r"([\\*_~`|>\[\]<@#:])")


def plain(text, limit=80):
    """One printable line with Discord formatting, links and mentions defused."""
    line = "".join(char for char in str(text) if char.isprintable())[:limit].strip() or "-"
    return MARKDOWN.sub(r"\\\1", line)


def duration(minutes):
    hours, rest = divmod(int(minutes), 60)
    return " ".join(part for part in (f"{hours}시간" if hours else "", f"{rest}분" if rest or not hours else "") if part)


def moment(expires_at):
    """Local clock time and a live countdown; Discord renders both in the reader's time zone."""
    stamp = int(datetime.fromisoformat(expires_at).timestamp())
    return f"<t:{stamp}:t> · <t:{stamp}:R>"


def _embed(title, color, description, fields, footer, now):
    embed = {"title": title[:256], "color": color, "footer": {"text": footer[:2048]}}
    if description:
        embed["description"] = description[:4096]
    if fields:
        embed["fields"] = [{"name": name[:256], "value": value[:1024], "inline": True} for name, value in fields[:25]]
    if now is not None:
        embed["timestamp"] = now.isoformat()
    return embed


def notice_embed(event, *, threshold=None, number=None, lease=None, extend_button=False, now=None):
    """Embed for one outbox event; `lease` is the live view built by the outbox, if any."""
    icon, color = STYLE.get(event, ("🔔", BLUE))
    title = f"{icon} {notice_text(event, threshold)}"
    footer = FOOTER if number is None else f"{FOOTER} · 사용권 번호 {number}"
    fields, description = [], ADVICE.get(event)
    if event == "shared_failed":
        footer = f"{FOOTER} · 공용 회차 {number}"
        description = "관리자 → 공용 작업에서 예약 충돌, 실행 실패 또는 마감 지연을 확인하세요."
    if description is None and event.rsplit("_", 1)[0] in {"registration", "revision", "deletion"}:
        description = SERVICE_ADVICE
    if lease:
        fields.append(("서비스", plain(lease["name"])))
        if event == "reservation_early" and lease.get("opening"):
            gap = lease["opening"]
            description = ("기존 예약은 그대로 유지됩니다. 포털에서 ‘선택한 빈 구간에서만 사용’으로 별도 신청하세요. "
                           "다른 신청이 먼저 들어오면 사용 가능 시간이 달라질 수 있습니다.")
            if gap.get("advance"):
                description = ("포털에서 ‘지금부터 이어서 사용’을 누르면 원래 종료 시각까지 계속 사용할 수 있습니다. "
                               "앞당긴 시간은 추가 사용 한도에서 차감됩니다. 선택하지 않으면 원래 예약이 유지됩니다.")
            else:
                fields.extend([("준비 후 시작 예상", moment(gap["start"])), ("반환 기한", moment(gap["end"])),
                               ("지금 신청 시", "최대 " + duration(gap["minutes"]))])
        if lease.get("scheduled_at"):
            for label, field in (("예약 시작", "scheduled_at"), ("예약 종료", "scheduled_end")):
                stamp = int(datetime.fromisoformat(lease[field]).timestamp())
                fields.append((label, f"<t:{stamp}:f>"))
            if event == "ready":
                title = "✅ 예약한 GPU 서비스가 준비되었습니다"
            if event == "reservation_delayed":
                description = lease.get("reservation_delay")
        if event == "completed" and lease.get("reason") in {"unused_auto_return", "idle_auto_return"}:
            if lease["reason"] == "unused_auto_return":
                title = "↩️ 미사용으로 GPU 사용권이 자동 반환되었습니다"
            else:
                title = "↩️ 장시간 유휴 상태로 GPU 사용권이 자동 반환되었습니다"
            color = AMBER
            description = "진행 중인 작업이 없는 것을 확인한 뒤 서비스를 안전하게 종료하고 GPU를 반환했습니다. 다시 사용하려면 포털에서 신청해 주세요."
        if event in {"idle_warning", "idle_final_warning"}:
            warning_kind = lease.get("idle_warning")
            if event == "idle_final_warning":
                title = "🚨 GPU 사용권 자동 반환 5분 전입니다"
                color = RED
                if lease.get("can_idle_keep", True):
                    description = "실제 GPU 작업이 시작되지 않으면 곧 사용권이 자동 반환됩니다. 계속 사용하시려면 ‘계속 사용할게요’를 누르거나 작업을 시작해 주세요."
                else:
                    description = "확인 유예를 이미 사용했습니다. 실제 GPU 작업을 시작하지 않으면 예정 시각에 사용권이 자동 반환됩니다."
            elif warning_kind == "suggest":
                title = "💡 장시간 유휴 중인 GPU 사용권 반환을 권유합니다"
                color = BLUE
                description = "마지막 작업 이후 오랫동안 추가 작업이 감지되지 않았습니다. 작업을 마쳤다면 다른 회원이 바로 쓸 수 있도록 반환해 주세요."
            elif warning_kind == "idle" or lease.get("last_used_at"):
                title = "⚠️ GPU 사용권이 장시간 유휴 상태입니다"
                description = "마지막 작업 이후 추가 GPU 작업이 감지되지 않았습니다. 계속 사용하시려면 ‘계속 사용할게요’를 누르거나 작업을 시작해 주세요."
            else:
                title = "⚠️ GPU 서비스가 아직 사용되지 않았습니다"
                description = "서비스 준비 완료 후 실제 GPU 작업이 감지되지 않았습니다. 계속 사용하시려면 ‘계속 사용할게요’를 누르거나 작업을 시작해 주세요."
            if lease.get("last_used_at"):
                fields.append(("마지막 사용", moment(lease["last_used_at"])))
            else:
                fields.append(("사용 상태", "준비 완료 후 미사용"))
            if lease.get("idle_return_at"):
                fields.append(("자동 반환 예정", moment(lease["idle_return_at"])))
            else:
                fields.append(("자동 반환", "예정 없음"))
            if lease.get("expires_at"):
                fields.append(("원래 종료 예정", moment(lease["expires_at"])))
        if event == "failed" and lease.get("reason") == "admin_takedown":
            # Not the member's job failing: an administrator ended the lease on purpose.
            title = "🛑 운영진이 GPU 서비스를 내렸습니다"
            color = GRAY
            description = "운영진이 서비스를 내리고 사용권을 끝냈습니다. 계속 쓰려면 다시 신청해 주세요."
        if event == "queued":
            fields.append(("사용 시간", duration(lease["minutes"])))
            if lease.get("position"):
                fields.append(("대기 순서", f"{lease['position']}번째"))
        if event == "ready" and lease.get("allocated_minutes") and lease.get("duration_mode") != "fixed":
            fields.append(("배정 사용 시간", duration(lease["allocated_minutes"])))
        if event in {"ready", "extended", "expiring"} and lease.get("expires_at"):
            fields.append(("종료 예정", moment(lease["expires_at"])))
            fields.append(("추가 사용 한도", f"{lease['extensions'] * lease['extension_minutes']}분 / "
                           f"{lease['max_extensions'] * lease['extension_minutes']}분 사용"))
        if event == "extended":
            description = "서비스 중단 없이 사용 시간이 연장되었습니다."
        if event == "expiring":
            color = RED if threshold == 1 else ORANGE
            if lease.get("extend_blocker"):
                description = f"{lease['extend_blocker']} 작업 내용을 저장해 주세요."
            else:
                where = "아래 연장 버튼으로" if extend_button else "포털에서"
                description = f"작업을 계속하려면 {where} 추가할 시간을 선택하세요."
    return _embed(title, color, description, fields, footer, now)


def portal_button(origin):
    """Link button to the portal, or None unless the configured origin is plain HTTPS."""
    parts = urlsplit(origin) if isinstance(origin, str) else None
    if (not parts or parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.path or parts.query or parts.fragment):
        return None
    return {"label": f"{parts.hostname} 바로가기", "url": origin + "/"}


def action_embed(result, now=None):
    """Ephemeral answer to a pressed button."""
    if result["action"] == "extend":
        amount = duration(result["minutes"]) + " " if result.get("minutes") else ""
        return _embed(f"➕ 사용권을 {amount}연장했습니다", GREEN, None,
                      [("새 종료 예정", moment(result["expires_at"]))], FOOTER, now)
    if result["action"] == "keep":
        fields = [("유예 기한", moment(result["grace_until"]))]
        if result.get("return_at"):
            fields.append(("자동 반환 예정", moment(result["return_at"])))
        return _embed("✅ 계속 사용 의사를 확인했습니다", GREEN,
                      "유예 시간 동안 실제 GPU 작업을 시작하면 경고가 자동으로 해제됩니다. 추가 유예는 실제 작업 후에만 가능합니다.",
                      fields, FOOTER, now)
    return _embed("↩️ 사용권 반환을 요청했습니다", BLUE,
                  "작업이 안전하게 종료되면 GPU가 반환됩니다. 포털에서 진행 상황을 볼 수 있습니다.", [], FOOTER, now)


def refusal_embed(reason, now=None):
    return _embed("⚠️ 요청을 처리할 수 없습니다", AMBER,
                  reason or "포털에서 사용권 상태를 확인해 주세요.", [], FOOTER, now)
