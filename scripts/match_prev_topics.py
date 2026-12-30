"""match_prev_topics.py — 이번 달 '이름만 새로 생긴' 키워드가 전월의 어떤 키워드와 같은 주제인지 AI로 대조
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
recount_prev_new.py 가 만든 prev_recount.json 의 각 키워드에 대해, 같은 유형(칭찬/불만/개선)의 전월 키워드 중
'같은 고객 반응'을 가리키는 것을 AI 가 고르게 하고, 전월 건수 = (재집계 리뷰 ∪ 매칭된 전월 키워드 리뷰)의 합집합 건수로 갱신한다.
전월 keywords.json 은 수정하지 않는다. 전월 데이터가 없는 첫 달은 할 일이 없어 exit 0. 한도 소진은 exit 3.
사용: python scripts/match_prev_topics.py --brand 슬룸 --month 2026-11
"""
import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from recount_prev_new import prev_month  # noqa: E402
POL_KO = {"praise": "칭찬", "complaint": "불만", "improvement": "개선요청"}


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)


def sample(k, rv, n=6):
    ids = [str(i) for i in (k.get("all_review_ids") or [])]
    texts = [str(rv[i]["text"])[:70].replace("\n", " ") for i in ids if i in rv and (rv[i].get("text") or "").strip()]
    return " | ".join(texts[:n])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand", required=True)
    ap.add_argument("--month", required=True)
    ap.add_argument("--model", default="sonnet")
    args = ap.parse_args()
    from claude_engine import ClaudeAnalyzer, is_quota, extract_json_from_response  # noqa: E402

    cur_d = ROOT / "docs" / "data" / args.brand / args.month
    if not (cur_d.parent / prev_month(args.month)).is_dir():
        eprint(f"  [SKIP] 전월({prev_month(args.month)}) 데이터 없음 — 대조할 것이 없습니다.")
        return
    rc = json.loads((cur_d / "prev_recount.json").read_text(encoding="utf-8"))
    prev_d = ROOT / "docs" / "data" / args.brand / rc["prev_month"]
    pk = json.loads((prev_d / "keywords.json").read_text(encoding="utf-8"))["by_intent"]
    prev_rv = json.loads((prev_d / "reviews.json").read_text(encoding="utf-8"))["reviews"]
    ck = json.loads((cur_d / "keywords.json").read_text(encoding="utf-8"))["by_intent"]
    cur_rv = json.loads((cur_d / "reviews.json").read_text(encoding="utf-8"))["reviews"]
    an = ClaudeAnalyzer(model=args.model)

    for pol in POL_KO:
        words = [w for w, c in rc["counts"].items() if c["type"] == pol]
        if not words:
            continue
        pk_by = {k["word"]: k for k in pk.get(pol, [])}
        ck_by = {k["word"]: k for k in ck.get(pol, [])}
        cur_txt = "\n".join(f"- {w}: {sample(ck_by[w], cur_rv)}" for w in words if w in ck_by)
        prev_txt = "\n".join(f"- {w} ({k.get('count')}건): {sample(k, prev_rv)}" for w, k in pk_by.items())
        prompt = (f"[{POL_KO[pol]}] 이번 달 키워드마다, 전월 키워드 중 **같은 고객 반응(같은 주제)**을 가리키는 것을 모두 골라라.\n"
                  "- 표현이 달라도 고객이 말하는 핵심이 같으면 같은 주제다(예: '일자목 개선'과 '거북목 완화').\n"
                  "- **범위가 거의 같은 것만** 고른다. '효과 좋음','효과 미흡','추천','편안함','통증 완화 효과','시원한 사용감','사용 편의성'처럼 "
                  "다른 많은 주제를 포괄하는 일반 키워드나, 훨씬 넓거나 전혀 다른 주제는 고르지 마라. 없으면 빈 배열.\n"
                  "- 전월 키워드 이름은 목록 글자 그대로만 써라.\n\n"
                  f"[이번 달 키워드]\n{cur_txt}\n\n[전월 키워드]\n{prev_txt}\n\n"
                  'JSON 객체로만 출력: {"이번달키워드": ["전월키워드", ...], ...}')
        try:
            raw = an.client.generate(model=an.model, prompt=prompt,
                                     system="당신은 한국어 리뷰 VOC 분류 전문가입니다. JSON으로만 답하세요.", temperature=0.0)
        except Exception as e:  # noqa: BLE001
            if is_quota(e):
                eprint(f"[STOP] 한도 소진 — 재실행 시 이어집니다. ({str(e)[:200]})")
                sys.exit(3)
            eprint(f"[ERROR] {str(e)[:200]}")
            sys.exit(2)
        res = extract_json_from_response(raw)
        if not isinstance(res, dict):
            eprint(f"[ERR] {pol}: JSON 아님")
            sys.exit(2)
        for w in words:
            matched = [m for m in (res.get(w) or []) if m in pk_by]
            c = rc["counts"][w]
            base_ids = set(c.get("recount_ids", c["ids"]))
            c["recount_ids"] = sorted(base_ids)
            ids = set(base_ids)
            for m in matched:
                ids |= {str(i) for i in (pk_by[m].get("all_review_ids") or [])}
            c["matched"] = matched
            c["ids"] = sorted(ids)
            c["count"] = len(ids)

    (cur_d / "prev_recount.json").write_text(json.dumps(rc, ensure_ascii=False, indent=2), encoding="utf-8")
    for w, c in sorted(rc["counts"].items(), key=lambda x: -x[1]["count"]):
        eprint(f"  {c['count']:>3}  {w}  <- {', '.join(c.get('matched') or []) or '-'}")


if __name__ == "__main__":
    main()
