"""consolidate_candidates.py — 신규 키워드 후보(불만·개선·칭찬)를 유사 항목끼리 통합 + 기존 이름 재사용
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
discover_keywords.py / discover_praise_keywords.py 가 뽑은 후보는 AI 클러스터링 특성상
  ① 같은 주제가 표현만 다르게 쪼개지고('소음 큼'/'소음이 심함'), 1건짜리가 대부분이며
  ② 매달 이름을 새로 지어 같은 주제가 월마다 다른 키워드가 된다
     (2026-10: 칭찬 신규 25개 중 9월과 같은 이름 4개, 불만 64개 중 2개 — 전월 비교가 깨짐).
그래서 유형(complaint/improvement/praise)별로 AI 1회 호출해
  - 비슷한 후보를 하나로 묶고,
  - 그 주제가 이미 있는 키워드(이번 달 keywords.json + 직전 2개월, 같은 유형)와 같으면
    그 이름을 **글자 그대로** 쓰게 한다(→ merge_discovered_keywords.py 가 기존 키워드에 합침).
후보 파일(keyword_candidates.json / keyword_candidates_praise.json)을 덮어쓴다. 원본은
*.orig.json 으로 1회 보관(재실행 시 항상 원본에서 다시 통합 → 결과가 누적 왜곡되지 않음).

사용:
  python scripts/consolidate_candidates.py --brand 슬룸 --month 2026-10            # 세 유형 모두
  python scripts/consolidate_candidates.py --brand 슬룸 --month 2026-10 --kinds praise
"""
import argparse, json, shutil, sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

LABEL = {"complaint": "불만(이미 겪은 불편)", "improvement": "개선요청(~해주세요/~하면 좋겠다)",
         "praise": "칭찬"}


def eprint(*a, **k):
    print(*a, file=sys.stderr, flush=True, **k)


def _prev_months(month, n=2):
    y, m = map(int, month.split("-"))
    out = []
    for _ in range(n):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        out.append(f"{y:04d}-{m:02d}")
    return out


def load_aliases():
    p = ROOT / "scripts" / "keyword_aliases.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def reference_names(brand, month, kind):
    """같은 유형의 기존 키워드 이름(이번 달 정식 키워드 + 직전 2개월). keyword_aliases.json 의 별칭은 제외."""
    alias = load_aliases().get(kind, {})
    names = [v for v in alias.values()]
    for mo in [month] + _prev_months(month):
        kp = ROOT / "docs" / "data" / brand / mo / "keywords.json"
        if not kp.is_file():
            continue
        for k in (json.loads(kp.read_text(encoding="utf-8")).get("by_intent", {}) or {}).get(kind, []) or []:
            w = (k.get("word") or "").strip()
            # 이번 달에 이미 채택된 '후보 자신'은 참조에서 뺀다(재실행 시 자기 자신에 끌려가지 않게)
            if not w or (mo == month and k.get("source") == "discovered"):
                continue
            if w not in names and w not in alias:
                names.append(w)
    return names


def consolidate(analyzer, kind, cands, refs, is_quota, extract_json):
    lines = [f"[{i}] {c['word']} ({c.get('count', 0)}건)" for i, c in enumerate(cands)]
    ref_txt = "\n".join(f"- {r}" for r in refs) if refs else "(없음)"
    prompt = (
        f"다음은 제품 리뷰에서 AI가 뽑은 '{LABEL[kind]}' 키워드 후보 목록이다.\n"
        "할 일:\n"
        "1) 같은 주제인데 표현만 다르게 쪼개진 후보를 하나의 그룹으로 묶어라"
        "(예: '소음 큼'/'소음이 심함'/'작동 소음' → 한 그룹). 1건짜리도 가까운 주제가 있으면 합쳐라.\n"
        "2) 그룹의 주제가 아래 [기존 키워드] 중 하나와 **의미가 같으면** canonical 에 그 기존 이름을 "
        "**한 글자도 바꾸지 말고 그대로** 써라. 기존 키워드가 여러 주제를 뭉뚱그린 더 넓은 묶음이면"
        "(예: '가성비'를 '구매 만족 요인(가격·디자인·추천·선물)'에) 쓰지 마라 — 같은 의미의 더 구체적인 "
        "기존 이름이 있으면 그것을, 없으면 짧고 명확한 한국어 명사구로 새 이름을 지어라(기존 문체와 비슷하게).\n"
        "3) 부위·기능·원인이 다르면 합치지 마라. 안전 관련(화상·전기 충격 등)이나 배송·포장·AS·가격 같은 "
        "구매 과정 문제는 제품 성능 문제와 섞지 마라.\n"
        "4) 모든 후보는 정확히 하나의 그룹에 한 번만 들어가야 한다.\n\n"
        f"[기존 키워드]\n{ref_txt}\n\n[후보 목록]\n" + "\n".join(lines) + "\n\n"
        'JSON 배열로만 출력: [{"canonical":"이름","members":[0,3,7]}]'
    )
    try:
        raw = analyzer.client.generate(model=analyzer.model, prompt=prompt,
                                        system="당신은 한국어 VOC 분석 전문가입니다. JSON으로만 답하세요.",
                                        temperature=0.1)
    except Exception as e:
        if is_quota(e):
            eprint(f"[STOP] 한도 소진 — 재실행 시 이어집니다. ({str(e)[:200]})"); sys.exit(3)
        eprint(f"[ERROR] {e}"); sys.exit(2)
    groups = extract_json(raw)
    if not isinstance(groups, list):
        eprint(f"[ERROR] {kind}: AI 응답 파싱 실패"); sys.exit(2)

    used, merged = set(), []
    for g in groups:
        if not isinstance(g, dict):
            continue
        name = str(g.get("canonical", "")).strip()
        idxs = [i for i in (g.get("members") or [])
                if isinstance(i, int) and 0 <= i < len(cands) and i not in used]
        if not name or not idxs:
            continue
        used.update(idxs)
        rids, samples = [], []
        for i in idxs:
            for r in cands[i].get("review_ids") or []:
                if r not in rids:
                    rids.append(r)
            samples.extend(cands[i].get("samples") or [])
        merged.append({"word": name, "type": kind, "count": len(rids), "review_ids": rids,
                       "samples": samples[:4], "merged_from": [cands[i]["word"] for i in idxs],
                       "existing": name in refs})
    for i, c in enumerate(cands):          # 그룹에 안 들어간 후보는 원본 유지(누락 방지)
        if i not in used:
            merged.append(dict(c, type=kind, merged_from=[c["word"]], existing=c["word"] in refs))
    merged.sort(key=lambda x: x["count"], reverse=True)
    return merged


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand", required=True)
    ap.add_argument("--month", required=True)
    ap.add_argument("--kinds", default="complaint,improvement,praise")
    ap.add_argument("--model", default="sonnet")
    args = ap.parse_args()
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]

    from claude_engine import ClaudeAnalyzer, is_quota, extract_json_from_response  # noqa: E402

    d = ROOT / "docs" / "data" / args.brand / args.month
    files = {"complaint": d / "keyword_candidates.json", "improvement": d / "keyword_candidates.json",
             "praise": d / "keyword_candidates_praise.json"}
    analyzer = None
    results = {}
    for path in dict.fromkeys(files[k] for k in kinds):
        if not path.is_file():
            eprint(f"  {path.name} 없음 — 건너뜀")
            continue
        orig = path.with_suffix(".orig.json")
        if not orig.is_file():
            shutil.copy2(path, orig)
        data = json.loads(orig.read_text(encoding="utf-8"))
        all_c = data.get("candidates") or []
        out = []
        for kind in [k for k in kinds if files[k] == path]:
            cands = [c for c in all_c if (c.get("type") or ("praise" if kind == "praise" else "complaint")) == kind]
            if len(cands) < 2:
                out.extend(cands)
                continue
            if analyzer is None:
                analyzer = ClaudeAnalyzer(model=args.model)
                if not analyzer.health_check():
                    err = str(getattr(analyzer, "last_error", "") or "")
                    if is_quota(err):
                        eprint(f"[STOP] 한도 소진 — 재실행 시 이어집니다. ({err[:200]})"); sys.exit(3)
                    eprint(f"[ERROR] Claude 무응답 ({err})"); sys.exit(2)
            refs = reference_names(args.brand, args.month, kind)
            eprint(f"  [{kind}] 후보 {len(cands)}개 · 기존 키워드 참조 {len(refs)}개 → AI 통합 중...")
            merged = consolidate(analyzer, kind, cands, refs, is_quota, extract_json_from_response)
            n_ex = sum(1 for m in merged if m.get("existing"))
            eprint(f"  [{kind}] {len(cands)}개 → {len(merged)}개 (기존 키워드로 흡수 {n_ex}개)")
            results[kind] = merged
            out.extend(merged)
        # 처리 안 한 유형(예: --kinds complaint 만) 후보는 원본 그대로 유지
        done_kinds = {k for k in kinds if files[k] == path}
        out.extend(c for c in all_c if c.get("type", "praise" if path == files["praise"] else "complaint")
                   not in done_kinds)
        data["candidates"] = out
        data["consolidated_from"] = len(all_c)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    for kind, merged in results.items():
        eprint(f"\n  ── {kind} ──")
        for m in merged:
            tag = "→기존" if m.get("existing") else "신규"
            src = ", ".join(m.get("merged_from", [])[:6])
            eprint(f"     [{tag}] {m['word']} ({m['count']})  ← {src}")


if __name__ == "__main__":
    main()
