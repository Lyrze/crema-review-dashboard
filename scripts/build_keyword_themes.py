"""build_keyword_themes.py — 월마다 이름이 달라지는 키워드를 '같은 주제'로 묶는 주제 표 생성
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
키워드는 매달 AI 발굴로 이름·쪼개는 단위가 달라진다(예: '통증 완화 효과' 한 덩어리 ↔ '목/어깨·엘보·발 통증 완화').
대시보드의 '전월 대비 신규·급증'이 키워드 단위로 비교하면 분류가 바뀐 것까지 급증으로 읽히므로,
그 달까지의 키워드 이름을 유형(칭찬/불만/개선)별로 AI에게 보여 같은 주제끼리 묶고 docs/data/{브랜드}/{월}/keyword_themes.json 에 저장한다.
월별 파일이라 새 달을 처리해도 지난달 화면은 바뀌지 않는다. 월별 파일이 없는 달(2026-11 이전)은 대시보드가
공용 docs/data/{브랜드}/keyword_themes.json 을 쓴다(이 스크립트는 공용 파일을 고치지 않는다).
묶이지 않은 키워드는 파일에 없고, 대시보드는 그 키워드를 '자기 이름의 주제'로 취급한다.
이전 묶음(그 달 파일 → 가장 가까운 앞 달 파일 → 공용 파일)을 입력으로 함께 줘 주제 이름을 유지한다. 한도 소진은 exit 3.
사용: python scripts/build_keyword_themes.py --brand 슬룸 --month 2026-12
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
POL_KO = {"praise": "칭찬", "complaint": "불만", "improvement": "개선요청"}


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand", required=True)
    ap.add_argument("--month", required=True)
    ap.add_argument("--model", default="sonnet")
    args = ap.parse_args()
    from claude_engine import ClaudeAnalyzer, is_quota, extract_json_from_response  # noqa: E402

    base = ROOT / "docs" / "data" / args.brand
    out_p = base / args.month / "keyword_themes.json"
    prev_files = [p for p in sorted(base.glob("*/keyword_themes.json"), reverse=True) if p.parent.name <= args.month]
    old_p = (prev_files + [base / "keyword_themes.json"])[0]
    old = json.loads(old_p.read_text(encoding="utf-8")) if old_p.is_file() else {}
    names = {p: {} for p in POL_KO}
    for kp in sorted(base.glob("*/keywords.json")):
        if kp.parent.name > args.month:
            continue
        bi = json.loads(kp.read_text(encoding="utf-8")).get("by_intent", {})
        for p in POL_KO:
            for k in bi.get(p, []):
                names[p][k["word"]] = names[p].get(k["word"], 0) + (k.get("count") or 0)
    an = ClaudeAnalyzer(model=args.model)
    result = {}
    for p in POL_KO:
        if not names[p]:
            result[p] = {}
            continue
        lst = "\n".join(f"- {w} ({c})" for w, c in sorted(names[p].items(), key=lambda x: -x[1]))
        prev = old.get(p) or {}
        prev_txt = "\n".join(f"- {t}: {', '.join(ws)}" for t, ws in prev.items()) or "(없음)"
        prompt = (f"[{POL_KO[p]}] 키워드 목록이다. **같은 고객 반응(같은 주제)**을 가리키는 키워드끼리 묶어라.\n"
                  "- 월마다 쪼개는 단위가 달라서 생긴 중복·세분화를 합치는 게 목적이다. 예: '통증 완화 효과', '목/어깨 통증 완화', '엘보 통증 완화', '발 통증·피로 완화', "
                  "'허리 통증 완화', '근육·관절 뭉침 완화' → 주제 '통증·결림 완화'.\n"
                  "- 신체 부위(목·어깨·허리·팔꿈치·발 등)만 다른 '통증 완화' 계열은 부위 불문 **하나의 주제**로 묶어라.\n"
                  "- 주제 이름은 짧고 구체적으로(너무 포괄적인 '효과 좋음' 같은 이름 금지). 한 주제는 2개 이상 키워드일 때만 만든다.\n"
                  "- 서로 다른 주제(소음 vs 진동, 배송 vs 반품 등)를 한 묶음에 넣지 마라. 한 키워드는 한 주제에만.\n"
                  "- 묶을 게 없는 키워드는 출력하지 마라. 키워드 이름은 목록 글자 그대로.\n"
                  "- 이전 묶음이 있으면 주제 이름과 구성을 가능한 한 유지하고 새 키워드만 추가·재배치하라.\n\n"
                  f"[이전 묶음]\n{prev_txt}\n\n[키워드(총건수)]\n{lst}\n\n"
                  'JSON 객체로만 출력: {"주제이름": ["키워드", ...], ...}')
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
            eprint(f"[ERR] {p}: JSON 아님")
            sys.exit(2)
        seen, themes = set(), {}
        for t, ws in res.items():
            ws = [w for w in (ws or []) if w in names[p] and w not in seen]
            if len(ws) >= 2:
                themes[str(t)] = ws
                seen.update(ws)
        result[p] = themes
        eprint(f"  [{POL_KO[p]}] 키워드 {len(names[p])}개 → 주제 {len(themes)}개 (묶인 키워드 {len(seen)}개)")
        for t, ws in themes.items():
            eprint(f"     {t}: {', '.join(ws)}")
    out_p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    eprint(f"[DONE] {out_p}")


if __name__ == "__main__":
    main()
