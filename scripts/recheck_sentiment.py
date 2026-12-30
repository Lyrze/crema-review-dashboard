"""recheck_sentiment.py — 감성 오판 의심 리뷰를 Claude로 재판정해 교정
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
별점 폴백 감성('부정어 포함하지만 결말은 긍정'류, 예: "아팠는데 풀렸어요")처럼
오판 소지가 큰 케이스를 Claude가 재판정해 reviews.json 의 sentiment 만 교정한다.

대상(의심 모집단): 기본 = ★4~5인데 sentiment='negative' (오판이 몰린 구간).
  --include-pos3 지정 시 ★3인데 sentiment='positive' 도 포함.

별점만 남긴 리뷰(본문 없음 / 쿠팡 "별점만 남기고…" 문구)는 AI 대상이 아니다 — 판정할 내용이 없어
전부 중립이 되므로 별점 기준(★4~5 긍정 · ★3 중립 · ★1~2 부정)으로 확정한다.

교정 반영: reviews.json sentiment 갱신 → products.json / summary.json 의
  긍정률·부정률·감성 카운트 재계산 (감성 외 필드·키워드 분류는 불변).

종료코드 계약(quota_retry 호환): 0=완료 · 3=한도 소진(이어받기) · 2=비한도 실패
이어받기: docs/data/{brand}/{month}/.sentiment_progress.json (완료 시 삭제)

사용:
  python scripts/quota_retry.py -- python scripts/recheck_sentiment.py --brand 슬룸 --months 2026-03,2026-04,2026-05
"""
import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from claude_engine import ClaudeClient  # noqa: E402
from classify_unclassified import is_quota  # noqa: E402
from convert_coupang import STARONLY_TEXT, star_sentiment  # noqa: E402

LABELS = {"긍정": "positive", "부정": "negative", "중립": "neutral"}


def eprint(*a, **k):
    print(*a, file=sys.stderr, flush=True, **k)


def is_staronly(r):
    return (r.get("text") or "").strip() in ("", STARONLY_TEXT)


def suspects(reviews, include_pos3, full=False):
    # full=True → 별점·라벨 무관 전건 재판정 (본문 있는 리뷰 전부)
    if full:
        return [rid for rid, r in reviews.items() if not is_staronly(r)]
    out = []
    for rid, r in reviews.items():
        if is_staronly(r):
            continue
        rt = r.get("rating") or 0
        s = r.get("sentiment")
        if rt >= 4 and s == "negative":
            out.append(rid)
        elif include_pos3 and rt == 3 and s == "positive":
            out.append(rid)
    return out


def recompute_products(reviews, products):
    """상품별 sentiment 카운트·긍정률·부정률 재계산 (다중귀속 멤버십 기준)."""
    agg = {}
    for r in reviews.values():
        s = r.get("sentiment", "neutral")
        for pn in (r.get("products") or ([r["product"]] if r.get("product") else [])):
            a = agg.setdefault(pn, Counter())
            a[s] += 1
    for p in products:
        a = agg.get(p["name"])
        if not a:
            continue
        pos, neu, neg = a.get("positive", 0), a.get("neutral", 0), a.get("negative", 0)
        tot = pos + neu + neg
        p["sentiment"] = {"positive": pos, "neutral": neu, "negative": neg}
        p["positive_rate"] = round(pos / tot * 100, 2) if tot else 0
        p["negative_rate"] = round(neg / tot * 100, 2) if tot else 0


def recompute_summary(reviews, summary):
    """summary KPI 의 긍정률·부정률 재계산 (감성 기준)."""
    c = Counter(r.get("sentiment", "neutral") for r in reviews.values())
    tot = sum(c.values())
    if not tot or "kpis" not in summary:
        return
    summary["kpis"]["positive_rate"] = round(c.get("positive", 0) / tot * 100, 2)
    summary["kpis"]["negative_rate"] = round(c.get("negative", 0) / tot * 100, 2)


def recheck_month(brand, month, cli, include_pos3, full=False):
    base = ROOT / "docs" / "data" / brand / month
    rpath = base / "reviews.json"
    if not rpath.is_file():
        eprint(f"  [WARN] {month}: reviews.json 없음 — 건너뜀")
        return None
    rdoc = json.loads(rpath.read_text(encoding="utf-8"))
    reviews = rdoc.get("reviews", {})

    mode = "full" if full else "targeted"
    prog_path = base / ".sentiment_progress.json"
    try:
        prog = json.loads(prog_path.read_text(encoding="utf-8")) if prog_path.is_file() else {}
    except Exception:
        prog = {}
    if prog.get("mode") and prog.get("mode") != mode:   # 다른 모드 진행분과 섞이지 않게 초기화
        prog = {}
    prog["mode"] = mode
    if prog.get("done"):
        eprint(f"  [SKIP] {month} 이미 감성 재검증 완료({mode})")
        return 0
    done = set(prog.get("done_ids", []))
    fixes = prog.get("fixes", {})   # rid -> new_sentiment(kr internal english)
    # 별점만 리뷰는 별점 기준으로 확정(이전 진행분에 남은 AI 판정도 덮어씀)
    fixes.update({rid: star_sentiment(r.get("rating") or None)
                  for rid, r in reviews.items() if is_staronly(r)})

    ids = [x for x in suspects(reviews, include_pos3, full=full) if x not in done]
    eprint(f"  {month}: 의심 {len(ids)+len(done)}건 · 남은 {len(ids)}건 (이미 {len(done)})")

    def save_prog():
        prog["done_ids"] = sorted(done)
        prog["fixes"] = fixes
        prog_path.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")

    B = 10
    consec_err = 0
    for i in range(0, len(ids), B):
        chunk = ids[i:i+B]
        lines = []
        for j, rid in enumerate(chunk):
            t = (reviews[rid].get("text") or "")[:220].replace("\n", " ")
            lines.append(f"({j}) {t}")
        prompt = ("각 상품 리뷰의 전반적 감성을 본문 내용 기준으로 판정하라(별점 무시). "
                  "제품 불만/문제 지적이 핵심이면 부정, 만족/호평이 핵심이면 긍정, "
                  "정보성·애매·혼재는 중립. '아팠는데 풀렸다' 처럼 부정어가 있어도 "
                  "결말이 만족이면 긍정이다.\n\n" + "\n".join(lines) +
                  '\n\nJSON 배열로만: [{"i":0,"s":"긍정"}]')
        try:
            raw = cli.generate("sonnet", prompt,
                               system="한국어 리뷰 감성 분석가. JSON으로만 답.", temperature=0.0)
        except Exception as e:  # noqa: BLE001
            if is_quota(e):
                save_prog()
                eprint(f"  [STOP] 한도 소진 — 진행분 저장(교정 {len(fixes)}건). 재실행 시 이어집니다. ({str(e)[:200]})")
                return "quota"
            # 비한도 오류: 이 배치 rid는 done 에 넣지 않음(미판정으로 남겨 재실행 시 재시도).
            # 연속 실패가 임계 이상이면(회로차단 등) 조용히 넘기지 말고 중단→상위에서 표면화(exit 2).
            consec_err += 1
            eprint(f"   [ERR] 배치: {str(e)[:100]} (연속 {consec_err})")
            if consec_err >= 3:
                save_prog()
                eprint("  [STOP] 비한도 연속 실패 3회 — 미완료로 중단(사람 확인 필요). done 표시 안 함.")
                return "fail"
            continue
        consec_err = 0
        # 2026-12: 답이 JSON 을 두 번(정정본 포함) 내놓는 경우가 있어 greedy 정규식은 통째로 파싱 실패 →
        # 첫 '[' 에서 시작하는 첫 JSON 값만 읽는다.
        jm = {}
        st = (raw or "").find("[")
        if st >= 0:
            try:
                arr, _ = json.JSONDecoder().raw_decode(raw[st:])
                for o in arr:
                    # '혼재' 등 정의 밖 라벨은 프롬프트 규칙(혼재=중립)대로 중립 처리
                    jm[int(o["i"])] = LABELS.get(str(o.get("s")).strip(), "neutral")
            except Exception:
                pass
        for j, rid in enumerate(chunk):
            new = jm.get(j)
            if new is None and not reviews[rid].get("sentiment"):
                continue  # 2026-12: 답이 빠진 리뷰를 done 처리하면 감성이 영구히 비므로 재시도 대상으로 남김
            done.add(rid)
            if new and new != reviews[rid].get("sentiment"):
                fixes[rid] = new
        save_prog()
        eprint(f"   {min(i+B,len(ids))}/{len(ids)} — 교정 후보 {len(fixes)}건")

    # 교정 적용
    changed = 0
    for rid, new in fixes.items():
        if rid in reviews and reviews[rid].get("sentiment") != new:
            reviews[rid]["sentiment"] = new
            changed += 1
    if changed:
        rpath.write_text(json.dumps(rdoc, ensure_ascii=False, indent=2), encoding="utf-8")
        ppath = base / "products.json"
        if ppath.is_file():
            pdoc = json.loads(ppath.read_text(encoding="utf-8"))
            plist = pdoc.get("products") if isinstance(pdoc, dict) else pdoc
            recompute_products(reviews, plist)
            ppath.write_text(json.dumps(pdoc, ensure_ascii=False, indent=2), encoding="utf-8")
        spath = base / "summary.json"
        if spath.is_file():
            sdoc = json.loads(spath.read_text(encoding="utf-8"))
            recompute_summary(reviews, sdoc)
            spath.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
    # 완료 판정: 대상 전부가 실제 판정됨(done 포함)일 때만 done=True.
    # 비한도 오류로 일부 배치가 건너뛰어졌으면 done 을 세우지 않아 재실행 시 이어받는다.
    # (과거엔 무조건 done=True → 미판정 리뷰가 Ollama 잠정감성인 채 영구 스킵되는 누수 버그가 있었음)
    not_processed = [rid for rid in ids if rid not in done]
    if not_processed:
        save_prog()
        eprint(f"  [WARN] {month}: {changed}건 교정했으나 {len(not_processed)}건 미판정 — done 미표시(재실행 시 이어감)")
        return "incomplete"
    # 완료 표시를 '보존'한다(삭제 금지). 과거엔 unlink 했다가, 다음 윈도우 재실행 시
    # 완료월이 '미시작'으로 보여 처음부터 재판정 → 감성 thrash(요동) 버그가 있었음(2026-07-14).
    prog["done"] = True
    save_prog()
    eprint(f"  [OK] {month}: {changed}건 감성 교정 · products/summary KPI 재계산")
    return changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand", required=True)
    ap.add_argument("--months", required=True)
    ap.add_argument("--include-pos3", action="store_true", help="★3인데 positive 인 것도 재검증")
    ap.add_argument("--full", action="store_true", help="별점·라벨 무관 전건 재판정")
    args = ap.parse_args()
    months = [m.strip() for m in args.months.split(",") if m.strip()]

    cli = ClaudeClient()
    try:
        if not (cli.generate("sonnet", "핑. 한 글자로만: ok", temperature=0.0) or "").strip():
            eprint("  [ERROR] Claude 무응답"); sys.exit(2)
    except Exception as e:  # noqa: BLE001
        if is_quota(e):
            eprint(f"  [STOP] 한도 소진 — 재실행 시 이어집니다. ({str(e)[:200]})"); sys.exit(3)
        eprint(f"  [ERROR] Claude 실패: {str(e)[:120]}"); sys.exit(2)

    any_ok = False
    any_incomplete = False   # 비한도 오류로 일부 미판정된 월이 있는가(→ 표면화)
    total_fix = 0
    for mo in months:
        eprint(f"\n===== {mo} =====")
        res = recheck_month(args.brand, mo, cli, args.include_pos3, full=args.full)
        if res == "quota":
            sys.exit(3)          # 한도 → 리셋 후 재시도
        if res in ("fail", "incomplete"):
            any_incomplete = True    # 비한도 미완료 → 조용히 완료로 넘기지 않음
            continue
        if res is None:
            continue
        any_ok = True
        total_fix += res
    if any_incomplete:
        eprint(f"\n  [미완료] 일부 월이 비한도 오류로 미완료 — 완료로 위장하지 않고 종료(exit 2). "
               f"원인(로그인/타임아웃 등) 확인 후 재실행하면 이어집니다. (교정 {total_fix}건은 반영됨)")
        sys.exit(2)
    eprint(f"\n  [완료] 총 {total_fix}건 감성 교정")
    sys.exit(0 if any_ok else 2)


if __name__ == "__main__":
    main()
