"""classify_topics.py — ⑦구매경험 VOC·⑧제품경험 토픽을 전체 리뷰 대상으로 AI 분류 + 재검증 + 신규 토픽
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
⑦·⑧은 원래 Taxonomy 단어 매칭으로만 리뷰를 골랐다(⑦은 매칭된 리뷰의 긍/부정만 AI 판정, ⑧은 AI 없음).
그래서 "마사지 기능도 베개도 다 좋아요", "생각보다 편하지 않아요"처럼 단어가 다른 리뷰가 빠졌다
(2026-10: 본문 리뷰 1,200건 중 326건이 ⑦·⑧ 어디에도 없음).

이 스크립트는 본문 있는 리뷰 전부를(별점만 리뷰는 내용이 없어 제외) 고정 토픽 목록으로 분류한다.
  1) 분류  : 리뷰별로 해당 토픽 + 그 토픽에 대한 긍정/중립/부정. 목록에 없는 제품 측면은 NEW 로 제안.
  2) 재검증: 모든 배정을 1건씩 다시 확인 — 토픽이 맞는지, 긍/부정이 맞는지(틀리면 교정·제외).
  3) 신규  : NEW 제안을 AI 1회로 묶어, 기존 토픽과 같은 뜻이면 그 토픽에 넣고, 아니면 3건 이상인
             묶음만 새 토픽으로 채택(그 외는 버림).
결과는 docs/data/{브랜드}/{월}/topic_assign.json — 대시보드 ⑦·⑧이 단어 매칭 결과에 합쳐 표시한다.

  · 진행분은 .topic_progress.json 에 저장 → 한도로 끊겨도 이어받기(exit 3 → quota_retry)
  · 채널 병합(스마트스토어·쿠팡) **후**에 실행해야 세 채널이 모두 들어간다.

사용:
  python scripts/classify_topics.py --brand 슬룸 --month 2026-10
  python scripts/classify_topics.py --brand 슬룸 --month 2026-10 --limit 24 --dry-run
"""
import argparse, json, sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

STARONLY = "별점만 남기고"
# ⑦ 구매경험 VOC — docs/index.html PVOC_TAXONOMY / scripts/pvoc_patterns.json 과 같은 이름
PVOC = {
    "pre": ("구매 전 탐색", {
        "광고 / PPL": "광고·유튜브·인스타·공구 등을 보고 구매했다는 언급, 광고와 실제의 차이",
        "제품 상세페이지": "상세페이지·설명서·사용법 안내의 충분함/부족함",
        "상담 (구매 전)": "구매 전에 판매자·상담원에게 문의/상담한 경험"}),
    "motive": ("구매 동기", {
        "통증 해결": "통증·결림·디스크·두통 등 몸의 불편을 해결하려고 샀다는 계기 또는 그 결과",
        "효도 / 선물": "부모님·가족·지인 선물로 구매",
        "지인 추천": "지인·가족 추천이나 입소문으로 구매",
        "재구매": "재구매·추가 구매·또 샀다"}),
    "post": ("구매 후 과정", {
        "배송": "배송 속도·포장·배송 상태",
        "반품 / 교환": "반품·교환·환불 과정이나 정책",
        "불량 / AS 접수": "AS 접수·수리 요청 과정",
        "하자 / 초기 불량": "받자마자/초기 작동 불량, 하자, 파손",
        "상담 (구매 후)": "구매 후 고객센터·상담·응대 경험"}),
}
# ⑧ 제품경험 — docs/index.html PRODUCT_TAXONOMY 과 같은 이름
PRODUCT = {
    "효과 / 효능": "마사지·통증 완화·시원함 등 제품 효과",
    "강도 / 세기": "마사지·진동·자극·공기압의 세기",
    "온열 / 발열": "온열·발열 기능, 온도",
    "소음 / 진동": "작동 소음, 진동음",
    "착용감 / 사용 편의": "착용감·편안함·사용·조작 편의",
    "디자인 / 외관": "디자인·색상·외관",
    "크기 / 무게": "크기·높이·길이·무게",
    "배터리 / 충전": "배터리 지속·충전·무선/유선",
    "내구성 / 품질": "만듦새·마감·내구성·고장",
    "가격 / 가성비": "가격·가성비·할인",
    "커버 / 세탁": "커버·세탁·위생",
    "벨크로 / 고정": "벨크로·찍찍이·밴드·고정력",
    "냄새": "냄새",
}
POL = ("pos", "neu", "neg")


def eprint(*a, **k):
    print(*a, file=sys.stderr, flush=True, **k)


def topic_list_text():
    out = ["[⑦ 구매경험 — g=pvoc]"]
    for col, (label, items) in PVOC.items():
        out.append(f"  ({label})")
        out += [f"   - {n}: {d}" for n, d in items.items()]
    out.append("[⑧ 제품경험 — g=product]")
    out += [f"   - {n}: {d}" for n, d in PRODUCT.items()]
    return "\n".join(out)


def valid(g, t):
    if g == "pvoc":
        return any(t in items for _, items in PVOC.values())
    return g == "product" and t in PRODUCT


def call(an, prompt, is_quota, extract, prog, ppath):
    try:
        raw = an.client.generate(model=an.model, prompt=prompt,
                                 system="당신은 한국어 리뷰 VOC 분류 전문가입니다. JSON으로만 답하세요.",
                                 temperature=0.0)
        res = extract(raw)
        if not isinstance(res, dict):
            raise ValueError("JSON 객체 아님")
        return res
    except Exception as e:  # noqa: BLE001
        ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
        if is_quota(e) or getattr(an.client, "_quota_seen", False):
            eprint(f"[STOP] 한도 소진 — 진행분 저장. 재실행 시 이어집니다. ({str(e)[:160]})"); sys.exit(3)
        raise


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand", required=True)
    ap.add_argument("--month", required=True)
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--batch", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--min-new", type=int, default=3, help="신규 토픽 채택 최소 리뷰 수")
    ap.add_argument("--dry-run", action="store_true", help="topic_assign.json 을 쓰지 않음")
    args = ap.parse_args()

    from claude_engine import ClaudeAnalyzer, is_quota, extract_json_from_response as ext  # noqa: E402

    d = ROOT / "docs" / "data" / args.brand / args.month
    reviews = json.loads((d / "reviews.json").read_text(encoding="utf-8")).get("reviews", {})
    ppath = d / ".topic_progress.json"
    prog = json.loads(ppath.read_text(encoding="utf-8")) if ppath.is_file() else {}
    prog.setdefault("cls", {})      # rid -> [[g, topic, pol], ...]  (topic 이 'NEW:이름' 이면 신규 제안)
    prog.setdefault("ver", {})      # "rid|g|topic" -> "pos|neu|neg|X"
    targets = [(rid, r) for rid, r in reviews.items()
               if (r.get("text") or "").strip() and STARONLY not in (r.get("text") or "")]
    if args.limit:
        targets = targets[:args.limit]
    an = ClaudeAnalyzer(model=args.model)
    if not an.health_check():
        err = str(getattr(an, "last_error", "") or "")
        if is_quota(err):
            eprint(f"[STOP] 한도 소진 ({err[:160]})"); sys.exit(3)
        eprint(f"[ERROR] Claude 무응답 ({err})"); sys.exit(2)

    # ── 1) 분류 ──
    todo = [(rid, r) for rid, r in targets if rid not in prog["cls"]]
    eprint(f"  [{args.month}] 본문 리뷰 {len(targets)}건 · 분류 남음 {len(todo)}건")
    tl = topic_list_text()
    for i in range(0, len(todo), args.batch):
        chunk = todo[i:i + args.batch]
        lines = "\n".join(f"<{rid}> (★{r.get('rating')}) {str(r.get('text') or '')[:450]}" for rid, r in chunk)
        prompt = (
            "각 리뷰가 아래 토픽 중 무엇을 **실제로 언급**하는지 고르고, 그 토픽에 대한 작성자의 평가를 "
            "pos(좋다)/neu(중립·사실만)/neg(나쁘다)로 달아라. 리뷰 전체 기분이 아니라 **그 토픽에 대한** 평가다.\n"
            "- 해당하는 토픽을 모두 고른다(여러 개 가능). 해당 없으면 빈 배열.\n"
            "- 제품 경험인데 ⑧ 목록에 맞는 토픽이 없으면 {\"g\":\"product\",\"t\":\"NEW:짧은 이름\",\"s\":..} 로 제안.\n"
            "- 구매 '동기'는 산 이유가 드러날 때만(예: '목디스크 때문에 샀어요' → 통증 해결 neu/pos).\n"
            "- 아직 사용 전·인사만 있는 리뷰는 배송/동기 언급이 없으면 빈 배열.\n\n"
            f"[토픽 목록]\n{tl}\n\n[리뷰]\n{lines}\n\n"
            'JSON 객체로만: {"리뷰ID":[{"g":"pvoc|product","t":"토픽명","s":"pos|neu|neg"}], ...}'
        )
        try:
            res = call(an, prompt, is_quota, ext, prog, ppath)
        except Exception as e:  # noqa: BLE001
            eprint(f"   [ERR] 분류 배치 실패: {str(e)[:160]}"); continue
        for rid, _ in chunk:
            out = []
            for a in res.get(rid) or res.get(str(rid)) or []:
                if not isinstance(a, dict):
                    continue
                g, t, s = a.get("g"), str(a.get("t") or "").strip(), a.get("s")
                if s not in POL:
                    continue
                if t.startswith("NEW:") and g == "product" and len(t) > 4:
                    out.append([g, t, s])
                elif valid(g, t) and [g, t] not in [x[:2] for x in out]:
                    out.append([g, t, s])
            prog["cls"][rid] = out
        ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
        eprint(f"   분류 {min(i + args.batch, len(todo))}/{len(todo)}")

    # ── 2) 재검증 (모든 배정) ──
    pairs = [(rid, g, t, s) for rid, v in prog["cls"].items() if rid in dict(targets)
             for g, t, s in v if f"{rid}|{g}|{t}" not in prog["ver"]]
    eprint(f"  재검증 남음 {len(pairs)}건")
    for i in range(0, len(pairs), 25):
        chunk = pairs[i:i + 25]
        lines = "\n".join(
            f"<{n}> [{'⑦' if g == 'pvoc' else '⑧'} {t.replace('NEW:', '신규 제안: ')} / {s}] "
            f"{str(reviews.get(rid, {}).get('text') or '')[:400]}"
            for n, (rid, g, t, s) in enumerate(chunk))
        prompt = (
            "각 줄은 리뷰와 그 리뷰에 붙인 [토픽 / 평가]다. 엄격하게 검수하라.\n"
            "- 리뷰가 그 토픽을 실제로 말하지 않으면 X.\n"
            "- 토픽은 맞는데 평가가 틀리면 맞는 값(pos/neu/neg)으로 고쳐라. 맞으면 그대로.\n"
            "- '아직 안 써봤다/효과는 지켜보겠다'를 효과 neg 로 본 것 등은 X.\n\n" + lines + "\n\n"
            'JSON 객체로만: {"0":"pos|neu|neg|X", ...}'
        )
        try:
            res = call(an, prompt, is_quota, ext, prog, ppath)
        except Exception as e:  # noqa: BLE001
            eprint(f"   [ERR] 재검증 배치 실패: {str(e)[:160]}"); continue
        for n, (rid, g, t, s) in enumerate(chunk):
            v = str(res.get(str(n)) or "X")
            prog["ver"][f"{rid}|{g}|{t}"] = v if v in POL else "X"
        ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
        eprint(f"   재검증 {min(i + 25, len(pairs))}/{len(pairs)}")

    # 확정 배정
    final = {}   # (g, topic) -> {rid: pol}
    news = {}    # 'NEW:이름' -> {rid: pol}
    dropped = 0
    for rid, v in prog["cls"].items():
        if rid not in dict(targets):
            continue
        for g, t, s in v:
            pol = prog["ver"].get(f"{rid}|{g}|{t}")
            if pol is None:
                continue
            if pol == "X":
                dropped += 1
                continue
            if t.startswith("NEW:"):
                news.setdefault(t[4:].strip(), {})[rid] = pol
            else:
                final.setdefault((g, t), {})[rid] = pol

    # ── 3) 신규 토픽 통합 ──
    new_topics = []
    if news:
        if "new_groups" not in prog or prog.get("new_src") != sorted(news):
            names = sorted(news)
            lines = "\n".join(f"[{i}] {n} ({len(news[n])}건)" for i, n in enumerate(names))
            prompt = (
                "제품 리뷰에서 기존 ⑧ 토픽에 안 맞아 새로 제안된 '제품 경험' 토픽들이다.\n"
                "1) 같은 뜻끼리 묶어라. 2) 묶음이 아래 기존 토픽과 같은 뜻이면 to 에 그 기존 이름을 그대로,\n"
                "   아니면 to 에 짧고 명확한 새 이름('A / B' 형식 권장)을 써라.\n\n"
                "[기존 ⑧ 토픽]\n" + "\n".join(f"- {n}" for n in PRODUCT) + "\n\n[제안]\n" + lines + "\n\n"
                'JSON 객체로만: {"groups":[{"to":"이름","members":[0,2]}]}'
            )
            res = call(an, prompt, is_quota, ext, prog, ppath)
            groups = []
            for gx in (res.get("groups") or []):
                if isinstance(gx, dict) and gx.get("to"):
                    mem = [names[i] for i in gx.get("members") or [] if isinstance(i, int) and 0 <= i < len(names)]
                    if mem:
                        groups.append({"to": str(gx["to"]).strip(), "members": mem})
            prog["new_groups"], prog["new_src"] = groups, names
            ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
        for gx in prog["new_groups"]:
            m = {}
            for n in gx["members"]:
                m.update(news.get(n, {}))
            if gx["to"] in PRODUCT:
                final.setdefault(("product", gx["to"]), {}).update({k: v for k, v in m.items()
                                                                  if k not in final.get(("product", gx["to"]), {})})
            elif len(m) >= args.min_new:
                final[("product", gx["to"])] = m
                new_topics.append({"group": "product", "name": gx["to"], "from": gx["members"]})

    n_rev = len({rid for m in final.values() for rid in m})
    eprint(f"  확정 배정 {sum(len(m) for m in final.values())}건 · 리뷰 {n_rev}/{len(targets)}건 · 재검증 제외 {dropped}건 · 신규 토픽 {len(new_topics)}개")
    for (g, t), m in sorted(final.items(), key=lambda x: (x[0][0], -len(x[1]))):
        c = {p: sum(1 for v in m.values() if v == p) for p in POL}
        eprint(f"     [{'⑦' if g == 'pvoc' else '⑧'}] {t}: {len(m)}건 (긍 {c['pos']} · 중 {c['neu']} · 부 {c['neg']})"
               + ("  ★신규" if any(nt["name"] == t for nt in new_topics) else ""))
    if args.dry_run:
        eprint("[dry-run] topic_assign.json 미작성"); return

    out = {"brand": args.brand, "month": args.month, "generated_at": datetime.now().isoformat(timespec="seconds"),
           "model": args.model, "reviews_total": len(targets), "reviews_assigned": n_rev,
           "pvoc": {}, "product": {}, "new_topics": new_topics}
    for (g, t), m in final.items():
        out[g][t] = m
    (d / "topic_assign.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    eprint(f"[DONE] {d / 'topic_assign.json'}")


if __name__ == "__main__":
    main()
