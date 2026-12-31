"""test_monthly_rules.py — 별점만 리뷰 감성 / 신규·급증 판정 단계 자체 시험 (AI 호출 없음, 임시 폴더만 사용)
사용: python scripts/test_monthly_rules.py
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_keyword_themes as themes  # noqa: E402
import claude_engine  # noqa: E402
import match_prev_topics as match  # noqa: E402
import recheck_sentiment as rs  # noqa: E402
import recount_prev_new as recount  # noqa: E402

STAR = rs.STARONLY_TEXT


def put(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def get(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "docs" / "data" / "B"


class StarOnly(Base):
    def test_rating_rule_and_body_untouched(self):
        rv = {f"s{n}": {"rating": n, "text": STAR, "sentiment": "neutral", "product": "P"} for n in range(1, 6)}
        rv["empty"] = {"rating": 5, "text": "", "product": "P"}
        rv["body"] = {"rating": 5, "text": "소음이 너무 커요", "sentiment": "positive", "product": "P"}
        d = self.base / "2026-11"
        put(d / "reviews.json", {"reviews": rv})
        # 수정 전에 끊긴 진행분: 별점만 리뷰가 중립으로 저장돼 있어도 별점 기준이 이긴다
        put(d / ".sentiment_progress.json", {"mode": "full", "done_ids": ["s5"], "fixes": {"s5": "neutral"}})
        cli = mock.Mock()
        cli.generate.return_value = '[{"i":0,"s":"부정"}]'
        with mock.patch.object(rs, "ROOT", self.root):
            rs.recheck_month("B", "2026-11", cli, False, full=True)
        out = {k: r["sentiment"] for k, r in get(d / "reviews.json")["reviews"].items()}
        self.assertEqual(out, {"s1": "negative", "s2": "negative", "s3": "neutral", "s4": "positive",
                               "s5": "positive", "empty": "positive", "body": "negative"})
        self.assertEqual(cli.generate.call_count, 1)
        self.assertNotIn(STAR, cli.generate.call_args[0][1])


class NewSurge(Base):
    def month(self, m, words):
        put(self.base / m / "keywords.json", {"by_intent": {"praise": [
            {"word": w, "count": 2, "all_review_ids": ["1", "2"]} for w in words]}})
        put(self.base / m / "reviews.json", {"reviews": {
            "1": {"rating": 5, "text": "좋아요"}, "2": {"rating": 5, "text": "편해요"}, "3": {"rating": 5, "text": STAR}}})

    def run_step(self, mod, month, reply):
        gen = mock.Mock(side_effect=reply if isinstance(reply, (list, Exception)) else None, return_value=reply)
        with mock.patch.object(mod, "ROOT", self.root), \
                mock.patch.object(sys, "argv", ["x", "--brand", "B", "--month", month]), \
                mock.patch.object(claude_engine.ClaudeAnalyzer, "health_check", return_value=True), \
                mock.patch.object(claude_engine.ClaudeClient, "generate", gen):
            try:
                mod.main()
                return 0, gen
            except SystemExit as e:
                return e.code, gen

    def test_first_month_has_nothing_to_compare(self):
        self.month("2026-01", ["가"])
        for mod in (recount, match):
            code, gen = self.run_step(mod, "2026-01", RuntimeError("호출되면 안 됨"))
            self.assertEqual((code, gen.call_count), (0, 0))
        self.assertEqual(self.run_step(themes, "2026-01", "{}")[0], 0)

    def test_quota_is_3_and_other_failure_is_2(self):
        self.month("2025-12", ["가"])
        self.month("2026-01", ["나"])
        self.assertEqual(self.run_step(recount, "2026-01", '{"1":["나"]}')[0], 0)
        for mod in (match, themes):
            self.assertEqual(self.run_step(mod, "2026-01", RuntimeError("hit your 5-hour limit · resets 8pm"))[0], 3)
            self.assertEqual(self.run_step(mod, "2026-01", RuntimeError("login"))[0], 2)
        self.month("2026-01", ["다"])
        self.assertEqual(self.run_step(recount, "2026-01", RuntimeError("hit your 5-hour limit"))[0], 3)
        self.assertEqual(self.run_step(recount, "2026-01", RuntimeError("login"))[0], 2)

    def test_recount_retries_bad_batch_and_restarts_when_targets_change(self):
        self.month("2025-12", ["가"])
        self.month("2026-01", ["나"])
        self.assertEqual(self.run_step(recount, "2026-01", ["깨진 응답", '{"1":["나"]}'])[0], 0)
        out = self.base / "2026-01" / "prev_recount.json"
        self.assertEqual(get(out)["counts"]["나"]["ids"], ["1"])
        self.assertEqual(self.run_step(recount, "2026-01", "{}")[1].call_count, 0)   # 이어받기
        self.month("2026-01", ["나", "다"])                                          # 채널 병합 등으로 대상 변경
        self.run_step(recount, "2026-01", '{"1":["나"],"2":["다"]}')
        self.assertEqual({w: c["count"] for w, c in get(out)["counts"].items()}, {"나": 1, "다": 1})

    def test_themes_do_not_touch_other_months(self):
        shared = self.base / "keyword_themes.json"
        put(shared, {"praise": {"옛주제": ["가", "나"]}})
        self.month("2025-12", ["가", "나"])
        self.month("2026-01", ["다"])
        self.month("2026-02", ["미래"])
        before = shared.read_bytes()
        code, gen = self.run_step(themes, "2026-01", '{"옛주제": ["가", "나", "다", "미래"]}')
        self.assertEqual((code, shared.read_bytes()), (0, before))
        self.assertIn("옛주제", gen.call_args.kwargs["prompt"])
        self.assertEqual(get(self.base / "2026-01" / "keyword_themes.json")["praise"], {"옛주제": ["가", "나", "다"]})
        self.assertEqual([p.parent.name for p in self.base.glob("*/keyword_themes.json")], ["2026-01"])


@unittest.skipUnless(shutil.which("node"), "node 없음")
class Top10Mark(unittest.TestCase):
    """docs/index.html 의 주제 비교(compareKwThemes) + Top10 표시(kwDeltaMark)"""

    def marks(self, cur, prev, recount_, theme):
        html = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
        fns = "\n".join(re.search(rf"^function {n}\(.*?^}}", html, re.M | re.S).group(0)
                        for n in ("kwDeltaMark", "compareKwThemes"))
        bi = [{"praise": [{"word": w, "all_review_ids": ids} for w, ids in d.items()]} for d in (cur, prev)]
        js = fns + f"""
        var r=compareKwThemes({json.dumps(bi[0])},{json.dumps(bi[1])},{json.dumps(recount_)},{json.dumps(theme)},{{}},null,null);
        var o={{}}; {json.dumps(list(cur))}.forEach(function(w){{ o[w]=kwDeltaMark(r.of.praise[w]).trim(); }});
        console.log(JSON.stringify([o,r.cards.length]));"""
        out = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, encoding="utf-8", check=True).stdout
        return json.loads(out)

    def test_mark_only_for_new_or_surge_cards(self):
        got, cards = self.marks(
            {"목 통증": [1, 2, 3, 4], "발 통증": [4, 5, 6, 7], "신규": [8, 9], "한건": [10], "재집계": [11, 12],
             "소폭증가": [13, 14, 15, 16], "같음": [17], "감소": [18]},
            {"통증": [91, 92], "소폭증가": [93], "같음": [94], "감소": [95, 96, 97]},
            {"counts": {"재집계": {"type": "praise", "ids": [98]}}},
            {"praise": {"통증 완화": ["통증", "목 통증", "발 통증"]}})
        self.assertEqual(got, {
            "목 통증": "▲+5", "발 통증": "▲+5",   # 주제 합집합 2→7(리뷰 4 는 한 번만), 같은 주제는 같은 표시
            "신규": "🆕", "한건": "", "재집계": "", "소폭증가": "", "같음": "", "감소": ""})
        self.assertEqual(cards, 2)

    def test_no_mark_beyond_visible_cards(self):
        got, cards = self.marks({f"k{i}": [i * 2, i * 2 + 1] for i in range(13)}, {}, None, {})
        self.assertEqual((cards, sum(v == "🆕" for v in got.values())), (12, 12))


if __name__ == "__main__":
    unittest.main()
