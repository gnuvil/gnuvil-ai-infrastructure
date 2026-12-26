"""Notification embeds: member text is defused and every event fits Discord's limits."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from discord_messages import STYLE, action_embed, duration, notice_embed, plain, portal_button, refusal_embed

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
LEASE = {"name": "ComfyUI · Image AI Studio", "minutes": 120, "position": 2, "expires_at": "2026-01-01T01:00:00+00:00",
         "extensions": 1, "max_extensions": 2, "extension_minutes": 30, "extend_blocker": None}


class MessageTests(unittest.TestCase):
    def test_member_text_cannot_become_link_mention_or_formatting(self):
        text = plain("[무료 GPU](https://evil.example) @everyone <@123456789012345678> `x` **굵게**\n둘째 줄")
        self.assertNotRegex(text, r"(?<!\\)[\[\]<>@`*]")
        self.assertNotIn("\n", text)
        self.assertEqual(plain("a" * 500), "a" * 80)
        self.assertEqual(plain("‮​"), "-")
        self.assertEqual(plain("ComfyUI · Image AI Studio"), "ComfyUI · Image AI Studio")

    def test_duration_is_plain_korean(self):
        self.assertEqual([duration(m) for m in (30, 60, 90, 120, 480)], ["30분", "1시간", "1시간 30분", "2시간", "8시간"])

    def test_portal_link_accepts_only_a_plain_https_origin(self):
        self.assertEqual(portal_button("https://ai.gnuvil.org"), {"label": "ai.gnuvil.org 바로가기", "url": "https://ai.gnuvil.org/"})
        for origin in (None, 5, "", "http://ai.gnuvil.org", "https://ai.gnuvil.org/", "https://ai.gnuvil.org/x",
                       "https://u:p@ai.gnuvil.org", "https://ai.gnuvil.org?x=1", "ftp://ai.gnuvil.org"):
            with self.subTest(origin=origin):
                self.assertIsNone(portal_button(origin))

    def test_every_event_fits_discord_limits(self):
        for event in STYLE:
            with self.subTest(event=event):
                embed = notice_embed(event, threshold=10, number=7, lease=LEASE, now=NOW)
                size = len(embed["title"]) + len(embed.get("description", "")) + len(embed["footer"]["text"]) + sum(
                    len(f["name"]) + len(f["value"]) for f in embed.get("fields", ()))
                self.assertLessEqual(len(embed["title"]), 256)
                self.assertLessEqual(size, 6000)
                self.assertIsInstance(embed["color"], int)
                self.assertEqual(embed["timestamp"], NOW.isoformat())
        self.assertNotIn("사용권 번호", notice_embed("test", now=NOW)["footer"]["text"])

    def test_expiring_wording_follows_what_can_be_done(self):
        free = notice_embed("expiring", threshold=10, lease=LEASE, extend_button=True)
        self.assertIn("아래 연장 버튼", free["description"])
        self.assertIn("추가할 시간을 선택", free["description"])
        portal_only = notice_embed("expiring", threshold=10, lease=LEASE)
        self.assertIn("포털에서", portal_only["description"])
        refused = notice_embed("expiring", threshold=1, lease={**LEASE, "extend_blocker": "다른 사용자가 대기 중이어서 연장할 수 없습니다."})
        self.assertIn("대기 중", refused["description"])
        self.assertNotIn("연장 버튼", refused["description"])
        self.assertNotEqual(free["color"], refused["color"])  # one minute left is shown in red

    def test_queue_and_ready_show_the_facts_a_member_needs(self):
        queued = {f["name"]: f["value"] for f in notice_embed("queued", lease=LEASE, number=3)["fields"]}
        self.assertEqual((queued["사용 시간"], queued["대기 순서"]), ("2시간", "2번째"))
        ready = {f["name"]: f["value"] for f in notice_embed("ready", lease=LEASE, number=3)["fields"]}
        self.assertIn("<t:1767229200:t>", ready["종료 예정"])
        self.assertIn("<t:1767229200:R>", ready["종료 예정"])
        self.assertEqual(ready["추가 사용 한도"], "30분 / 60분 사용")

    def test_button_replies_are_private_embeds(self):
        done = action_embed({"action": "extend", "expires_at": "2026-01-01T01:30:00+00:00"}, NOW)
        self.assertIn("연장", done["title"])
        self.assertIn("<t:1767231000:t>", done["fields"][0]["value"])
        self.assertIn("반환", action_embed({"action": "release"}, NOW)["title"])
        self.assertEqual(refusal_embed("이미 만료된 사용권입니다.")["description"], "이미 만료된 사용권입니다.")
        self.assertIn("포털", refusal_embed("")["description"])


if __name__ == "__main__":
    unittest.main()
