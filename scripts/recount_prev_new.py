"""recount_prev_new.py — 이번 달 '이름이 새로 생긴' 키워드가 전월 리뷰에도 있었는지 전월 본문 리뷰로 재집계
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
키워드 이름은 매달 AI 발굴로 새로 지어지므로, 전월 keywords.json 에 이름이 없다고 해서 '고객 반응이 새로 생긴 것'은 아니다.
→ 이번 달 신규 이름 키워드(전월 목록에 없는 것)를 전월 본문 리뷰에 적용해 건수를 센다. 전월 파일은 건드리지 않고
  docs/data/{브랜드}/{월}/prev_recount.json 에 저장 → 대시보드 '전월 대비 신규·급증'이 이 값을 우선 사용.
진행분은 prev_recount.progress.json 에 저장돼 한도로 끊겨도 이어받는다(exit 3).
대상 키워드가 바뀌면(채널 병합 등) 진행분을 버리고 다시 센다. 전월 데이터가 없는 첫 달은 할 일이 없어 exit 0.
사용: python scripts/recount_prev_new.py --brand 슬룸 --month 2026-11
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
STARONLY = "별점만 남기고"
POLS = ("praise", "complaint", "improvement")
POL_KO = {"praise": "칭찬", "complaint": "불만", "improvement": "개선요청"}


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)


def prev_month(m):
    y, mo = int(m[:4]), int(m[5:7])
    return f"{y - 1}-12" if mo == 1 else f"{y}-{mo - 1:02d}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand", required=True)
    ap.add_argument("--month", required=True)
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--batch", type=int, default=25)
    ap.add_argument("--min-count", type=int, default=2, help="이번 달 이 건수 이상인 신규 이름만 대상")
    args = ap.parse_args()
    from claude_engine import ClaudeAnalyzer, is_quota, extract_json_from_response  # noqa: E402

    base = ROOT / "docs" / "data" / args.brand
    cur_d, prev_d = base / args.month, base / prev_month(args.month)
    if not prev_d.is_dir():
        eprint(f"  [SKIP] 전월({prev_month(args.month)}) 데이터 없음 — 재집계할 것이 없습니다.")
        return
    ck = json.loads((cur_d / "keywords.json").read_text(encoding="utf-8"))["by_intent"]
    pk = json.loads((prev_d / "keywords.json").read_text(encoding="utf-8"))["by_intent"]
    cur_rv = json.loads((cur_d / "reviews.json").read_text(encoding="utf-8"))["reviews"]
    prev_rv = json.loads((prev_d / "reviews.json").read_text(encoding="utf-8"))["reviews"]
    prev_names = {k["word"] for p in POLS for k in pk.get(p, [])}

    targets = {}  # word -> (pol, [sample texts])
    for p in POLS:
        for k in ck.get(p, []):
            if k["word"] in prev_names or (k.get("count") or 0) < args.min_count:
                continue
            ids = [str(i) for i in (k.get("all_review_ids") or [])]
            samples = [str(cur_rv[i]["text"])[:140] for i in ids if i in cur_rv and (cur_rv[i].get("text") or "").strip()][:3]
            targets[k["word"]] = (p, samples)
    eprint(f"  신규 이름 키워드 {len(targets)}개를 {prev_month(args.month)} 본문 리뷰에 재적용")

    texts = [(rid, r) for rid, r in prev_rv.items()
             if (r.get("text") or "").strip() and STARONLY not in (r.get("text") or "")]
    ppath = cur_d / "prev_recount.progress.json"
    prog = json.loads(ppath.read_text(encoding="utf-8")) if ppath.is_file() else {}
    # 이전 진행분은 그때의 대상 키워드로만 물은 결과 — 대상이 바뀌면 새 키워드가 0건(=거짓 신규)이 되므로 버린다
    if prog.get("targets") != sorted(targets):
        prog = {"targets": sorted(targets), "done": {}}
    todo = [(rid, r) for rid, r in texts if rid not in prog["done"]] if targets else []
    eprint(f"  전월 본문 리뷰 {len(texts)}건 (남음 {len(todo)}건)")

    kw_txt = "\n".join(f"[{POL_KO[p]}] {w} — 예: " + " | ".join(s) for w, (p, s) in targets.items())
    an = ClaudeAnalyzer(model=args.model)
    if todo and not an.health_check():
        err = str(getattr(an, "last_error", "") or "")
        eprint(f"[STOP] Claude 응답 없음 — {err[:200]}")
        sys.exit(3 if is_quota(err) else 2)
    fails = 0
    batches = [todo[i:i + args.batch] for i in range(0, len(todo), args.batch)]
    for batch in batches:
        rv_txt = "\n".join(f"<{rid}> (★{r.get('rating')}) {str(r.get('text'))[:400]}" for rid, r in batch)
        prompt = ("아래 리뷰가 [키워드 목록]의 키워드가 말하는 내용을 언급하면(짧거나 다른 표현이어도 같은 뜻이면) 모두 배정하라. "
                  "이번 달 키워드 배정과 같은 넓이의 기준이다. 전혀 무관하거나 반대 의미(예: 칭찬 키워드인데 불만)면 배정하지 마라. "
                  "한 리뷰에 여러 키워드가 가능하다. 키워드 이름은 목록 글자 그대로만 쓰고 없으면 빈 배열.\n\n"
                  f"[키워드 목록]\n{kw_txt}\n\n[리뷰]\n{rv_txt}\n\n"
                  'JSON 객체로만 출력: {"리뷰ID": ["키워드", ...], ...}')
        try:
            raw = an.client.generate(model=an.model, prompt=prompt,
                                     system="당신은 한국어 리뷰 VOC 분류 전문가입니다. JSON으로만 답하세요.", temperature=0.0)
            res = extract_json_from_response(raw)
            if not isinstance(res, dict):
                raise ValueError("JSON 객체 아님")
        except Exception as e:  # noqa: BLE001
            if is_quota(e) or getattr(an.client, "_quota_seen", False):
                ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
                eprint(f"[STOP] 한도 소진 — 진행분 저장 ({len(prog['done'])}건). {str(e)[:200]}")
                sys.exit(3)
            fails += 1
            eprint(f"   [ERR] {str(e)[:120]}")
            if fails >= 3:
                sys.exit(2)
            batches.append(batch)   # 뒤에서 재시도 — 빠뜨린 채 끝내면 전월 건수가 모자라 거짓 신규가 된다
            continue
        fails = 0
        for rid, _ in batch:
            prog["done"][rid] = [w for w in (res.get(rid) or res.get(str(rid)) or []) if w in targets]
        ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
        eprint(f"   {len(prog['done'])}/{len(texts)}")

    counts = {w: {"type": p, "count": 0, "ids": []} for w, (p, _) in targets.items()}
    for rid, ws in prog["done"].items():
        for w in ws:
            if w in counts:
                counts[w]["count"] += 1
                counts[w]["ids"].append(rid)
    out = {"prev_month": prev_month(args.month), "counts": counts}
    (cur_d / "prev_recount.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    for w, c in sorted(counts.items(), key=lambda x: -x[1]["count"]):
        eprint(f"   {c['count']:>3}  {w}")
    eprint("[DONE] prev_recount.json")


if __name__ == "__main__":
    main()
