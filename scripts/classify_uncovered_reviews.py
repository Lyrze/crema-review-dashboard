"""classify_uncovered_reviews.py — 어떤 키워드에도 안 잡힌 본문 리뷰를 기존 키워드로 AI 분류
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
키워드는 정규식 추출 + AI 재분류 + 신규 발굴로 만들어지지만, 그래도 본문이 있는 리뷰의 상당수가
어느 키워드에도 안 들어갔다(2026-10: 1,490건 중 723건 미포착, 별점만 리뷰 290건 제외 시 433건).
예: "찍찍이가 너무 약해서 잘 떨어져요"(→ 벨크로/고정 불량), "좋아요 잘 받았습니다"(→ 만족).
발굴 스크립트는 감성별(부정/긍정) 미포착만 보고 '새 주제'로 묶는 용도라, 긍정 리뷰 속 불만처럼
혼합 리뷰나 기존 키워드에 해당하는 리뷰는 빠지기 쉽다.

이 스크립트는 그런 리뷰를 **이번 달 keywords.json 의 기존 키워드 이름 목록 안에서만** 분류한다
(새 키워드는 만들지 않음 — 새 주제는 발굴 단계의 몫). 한 리뷰가 칭찬과 불만을 함께 말하면 여러
키워드에 들어갈 수 있고, 해당 키워드가 없으면 비워 둔다(억지 배정 금지).

  · 대상: 본문 있음 + "별점만 남기고…" 아님 + 어떤 키워드 all_review_ids 에도 없음
  · 배치(기본 15건)로 Claude 호출, 결과는 .uncovered_progress.json 에 저장 → 중단돼도 이어받기
  · 반영: 키워드 all_review_ids/reviews/count/by_product/review_samples 에 추가
  · 종료코드: 0 완료 / 3 한도 소진(quota_retry 가 리셋 후 재실행) / 2 비한도 실패

사용:
  python scripts/classify_uncovered_reviews.py --brand 슬룸 --month 2026-10
  python scripts/classify_uncovered_reviews.py --brand 슬룸 --month 2026-10 --dry-run --limit 30
"""
import argparse, json, shutil, sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

STARONLY = "별점만 남기고"
POLS = ("praise", "complaint", "improvement")
POL_KO = {"praise": "칭찬", "complaint": "불만", "improvement": "개선요청"}
MAX_SAMPLES = 50


def eprint(*a, **k):
    print(*a, file=sys.stderr, flush=True, **k)


def build_prompt(batch, names):
    kw_txt = "\n".join(f"[{POL_KO[p]}] " + " / ".join(names[p]) for p in POLS)
    rv_txt = "\n".join(f"<{rid}> (★{r.get('rating')}) {str(r.get('text') or '')[:400]}" for rid, r in batch)
    return (
        "아래 리뷰들을 [키워드 목록] 안의 키워드로만 분류하라.\n"
        "- 리뷰가 그 키워드 내용을 **분명히** 말할 때만 배정한다. 애매하면 배정하지 마라.\n"
        "- 한 리뷰가 칭찬과 불만을 함께 말하면 둘 다 배정할 수 있다(예: '성능은 좋은데 찍찍이가 약해요').\n"
        "- 불만=이미 겪은 불편, 개선요청=명시적으로 '~해주세요/~하면 좋겠다'고 요청한 것.\n"
        "- 키워드 이름은 목록에 있는 글자 그대로 써라. 목록에 없는 이름을 만들지 마라.\n"
        "- 해당 키워드가 없으면 빈 배열로 둬라.\n\n"
        f"[키워드 목록]\n{kw_txt}\n\n[리뷰]\n{rv_txt}\n\n"
        'JSON 객체로만 출력: {"리뷰ID": [{"intent":"praise|complaint|improvement","keyword":"이름"}], ...}'
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand", required=True)
    ap.add_argument("--month", required=True)
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--batch", type=int, default=15)
    ap.add_argument("--limit", type=int, default=0, help="대상 리뷰 수 제한(시험용)")
    ap.add_argument("--dry-run", action="store_true", help="AI 분류만 하고 keywords.json 은 안 바꿈")
    args = ap.parse_args()

    from claude_engine import ClaudeAnalyzer, is_quota, extract_json_from_response  # noqa: E402

    d = ROOT / "docs" / "data" / args.brand / args.month
    rpath, kpath, ppath = d / "reviews.json", d / "keywords.json", d / ".uncovered_progress.json"
    reviews = json.loads(rpath.read_text(encoding="utf-8")).get("reviews", {})
    kdata = json.loads(kpath.read_text(encoding="utf-8"))
    bi = kdata.setdefault("by_intent", {})
    names = {p: [k.get("word") for k in bi.get(p, []) if k.get("word")] for p in POLS}
    covered = {str(i) for p in POLS for k in bi.get(p, []) for i in (k.get("all_review_ids") or k.get("reviews") or [])}

    prog = json.loads(ppath.read_text(encoding="utf-8")) if ppath.is_file() else {"done": {}}
    targets = [(rid, r) for rid, r in reviews.items()
               if str(rid) not in covered and (r.get("text") or "").strip()
               and STARONLY not in (r.get("text") or "")]
    if args.limit:
        targets = targets[:args.limit]
    todo = [(rid, r) for rid, r in targets if rid not in prog["done"]]
    eprint(f"  [{args.month}] 키워드 미포착 본문 리뷰 {len(targets)}건 (이어받기 완료 {len(targets) - len(todo)}건, 남음 {len(todo)}건)")

    if todo:
        an = ClaudeAnalyzer(model=args.model)
        if not an.health_check():
            err = str(getattr(an, "last_error", "") or "")
            if is_quota(err):
                eprint(f"[STOP] 한도 소진 — 재실행 시 이어집니다. ({err[:200]})"); sys.exit(3)
            eprint(f"[ERROR] Claude 무응답 ({err})"); sys.exit(2)
        fails = 0
        for i in range(0, len(todo), args.batch):
            batch = todo[i:i + args.batch]
            try:
                raw = an.client.generate(model=an.model, prompt=build_prompt(batch, names),
                                         system="당신은 한국어 리뷰 VOC 분류 전문가입니다. JSON으로만 답하세요.",
                                         temperature=0.0)
                res = extract_json_from_response(raw)
                if not isinstance(res, dict):
                    raise ValueError("JSON 객체 아님")
            except Exception as e:  # noqa: BLE001
                if is_quota(e) or getattr(an.client, "_quota_seen", False):
                    ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
                    eprint(f"[STOP] 한도 소진 — 진행분 저장({len(prog['done'])}건). 재실행 시 이어집니다. ({str(e)[:160]})")
                    sys.exit(3)
                fails += 1
                eprint(f"   [ERR] 배치 실패({fails}): {str(e)[:160]}")
                if fails >= 3:
                    ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
                    eprint("[STOP] 연속 실패 3회 — 사람 확인 필요"); sys.exit(2)
                continue
            fails = 0
            for rid, _ in batch:
                out = []
                for a in res.get(rid) or res.get(str(rid)) or []:
                    if not isinstance(a, dict):
                        continue
                    p, w = a.get("intent"), str(a.get("keyword") or "").strip()
                    if p in POLS and w in names[p] and (p, w) not in out:
                        out.append((p, w))
                prog["done"][rid] = out
            ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
            eprint(f"   {min(i + args.batch, len(todo))}/{len(todo)}")

    # ── 2차: 특정 주제 없는 '전반적 평가' 리뷰 (2026-11-11) ──
    #   1차는 구체적 주제가 있을 때만 배정해서 "좋아요 좋아요", "잘 쓰고 있어요", "그냥 그래요" 같은
    #   전반적 평가 리뷰가 남았다. 이런 리뷰만 칭찬 '만족' / 불만 '효과 미흡'으로 보낸다(키워드가 있을 때).
    #   사용 전·후기 예고·효과 기대·구매 사유만·배송/인사·질문은 칭찬/불만이 아니므로 미배정 유지.
    prog.setdefault("generic", {})
    gen_pos = "만족" if "만족" in names["praise"] else None
    gen_neg = "효과 미흡" if "효과 미흡" in names["complaint"] else None
    gen_todo = [(rid, r) for rid, r in targets
                if rid in prog["done"] and not prog["done"][rid] and rid not in prog["generic"]]
    if gen_todo and (gen_pos or gen_neg) and not args.dry_run:
        eprint(f"  2차(전반적 평가) 대상 {len(gen_todo)}건...")
        an3 = ClaudeAnalyzer(model=args.model)
        for i in range(0, len(gen_todo), 25):
            chunk = gen_todo[i:i + 25]
            lines = "\n".join(f"<{rid}> (★{r.get('rating')}) {str(r.get('text') or '')[:300]}" for rid, r in chunk)
            prompt = (
                "각 리뷰를 셋 중 하나로 분류하라.\n"
                "- POS: 제품을 **써 본 뒤** 전반적으로 좋다/만족한다/잘 쓰고 있다고 평가 (예: '좋아요', "
                "'잘 사용하고 있어요', '생각보다 괜찮네요', '마음에 들어요').\n"
                "- NEG: 제품을 써 본 뒤 전반적으로 별로다/기대 이하라고 평가 (예: '그냥 그래요', '좋진 않아요').\n"
                "- NONE: 아직 사용 전·후기 예고, 효과를 기대/바라는 말, 구매 이유만, 배송·수령 인사, "
                "질문, 의미 없는 말.\n애매하면 NONE.\n\n" + lines + "\n\n"
                'JSON 객체로만 출력: {"리뷰ID": "POS|NEG|NONE", ...}'
            )
            try:
                raw = an3.client.generate(model=an3.model, prompt=prompt,
                                          system="당신은 한국어 리뷰 분류 전문가입니다. JSON으로만 답하세요.",
                                          temperature=0.0)
                res = extract_json_from_response(raw)
                if not isinstance(res, dict):
                    raise ValueError("JSON 객체 아님")
            except Exception as e:  # noqa: BLE001
                ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
                if is_quota(e) or getattr(an3.client, "_quota_seen", False):
                    eprint(f"[STOP] 한도 소진 — 재실행 시 이어집니다. ({str(e)[:160]})"); sys.exit(3)
                eprint(f"[ERROR] 2차 분류 실패: {str(e)[:160]}"); sys.exit(2)
            for rid, _ in chunk:
                lab = str(res.get(rid) or res.get(str(rid)) or "NONE").upper()
                prog["generic"][rid] = lab
                if lab == "POS" and gen_pos:
                    prog["done"][rid] = [("praise", gen_pos)]
                elif lab == "NEG" and gen_neg:
                    prog["done"][rid] = [("complaint", gen_neg)]
            ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")

    # ── 불만·개선 배정 재검증 (2026-11-11) ──
    #   1차 분류에서 "소음·진동 약함" 리뷰가 '배송 지연'에, "아직 효과 체감 전" 리뷰가 '효과 미흡'에
    #   들어가는 등 불만·개선 쪽 오배정이 섞였다. 칭찬보다 오배정 비용이 커서(불만 수치 왜곡) 이 둘만
    #   배정 1건씩 다시 묻는다. 결과는 prog["verified"]["rid|intent|keyword"] = true/false.
    prog.setdefault("verified", {})
    pairs = [(rid, p, w) for rid, v in prog["done"].items() for p, w in v
             if p in ("complaint", "improvement") and f"{rid}|{p}|{w}" not in prog["verified"]]
    if pairs and not args.dry_run:
        eprint(f"  불만·개선 배정 재검증 {len(pairs)}건...")
        an2 = ClaudeAnalyzer(model=args.model)
        for i in range(0, len(pairs), 20):
            chunk = pairs[i:i + 20]
            lines = "\n".join(f"<{n}> [{POL_KO[p]}: {w}] (★{reviews.get(rid, {}).get('rating')}) "
                              f"{str(reviews.get(rid, {}).get('text') or '')[:400]}"
                              for n, (rid, p, w) in enumerate(chunk))
            prompt = (
                "각 줄은 리뷰와, 그 리뷰에 붙인 키워드다. 리뷰가 그 키워드 내용을 **실제로 말하는지** 판정하라.\n"
                "- 불만: 리뷰 작성자가 그 문제를 이미 겪었다고 분명히 말해야 true. 아직 안 써봤다/효과는 지켜보겠다/"
                "기대 중이다 같은 말은 false. 다른 주제의 불만이면(예: 소음 이야기에 '배송 지연') false.\n"
                "- 개선요청: '~해주세요/~하면 좋겠다/~였으면' 같은 바람을 그 주제로 말해야 true.\n"
                "- 애매하면 false.\n\n" + lines + "\n\n"
                'JSON 객체로만 출력: {"0": true, "1": false, ...}'
            )
            try:
                raw = an2.client.generate(model=an2.model, prompt=prompt,
                                          system="당신은 엄격한 VOC 검수자입니다. JSON으로만 답하세요.",
                                          temperature=0.0)
                res = extract_json_from_response(raw)
                if not isinstance(res, dict):
                    raise ValueError("JSON 객체 아님")
            except Exception as e:  # noqa: BLE001
                ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
                if is_quota(e) or getattr(an2.client, "_quota_seen", False):
                    eprint(f"[STOP] 한도 소진 — 재실행 시 이어집니다. ({str(e)[:160]})"); sys.exit(3)
                eprint(f"[ERROR] 재검증 실패: {str(e)[:160]}"); sys.exit(2)
            for n, (rid, p, w) in enumerate(chunk):
                prog["verified"][f"{rid}|{p}|{w}"] = bool(res.get(str(n)) is True)
            ppath.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")

    def ok(rid, p, w):
        return p == "praise" or prog["verified"].get(f"{rid}|{p}|{w}", False)

    # 집계 — 이 스크립트가 배정한 전체(이전 실행분 포함). 재검증 탈락분은 keywords.json 에서 뺀다.
    add_kw, drop_kw = {}, {}
    for rid, v in prog["done"].items():
        for p, w in v:
            (add_kw if ok(rid, p, w) else drop_kw).setdefault((p, w), []).append(rid)
    n_rv = sum(1 for rid, v in prog["done"].items() if any(ok(rid, p, w) for p, w in v))
    eprint(f"  배정 확정 {sum(len(x) for x in add_kw.values())}건(리뷰 {n_rv}건) · 재검증 탈락 {sum(len(x) for x in drop_kw.values())}건")
    for (p, w), ids in sorted(add_kw.items(), key=lambda x: -len(x[1]))[:25]:
        eprint(f"     [{POL_KO[p]}] {w} +{len(ids)}")
    if args.dry_run:
        eprint("[dry-run] keywords.json 미변경"); return

    by_word = {p: {k.get("word"): k for k in bi.get(p, [])} for p in POLS}
    added = removed = 0
    for key in set(add_kw) | set(drop_kw):
        p, w = key
        k = by_word[p].get(w)
        if not k:
            continue
        have = [str(x) for x in (k.get("all_review_ids") or k.get("reviews") or [])]
        drop = set(drop_kw.get(key, []))
        new = [r for r in add_kw.get(key, []) if r not in have]
        ids = [r for r in have if r not in drop] + new
        if ids == have:
            continue
        added += len(new)
        removed += len(have) - len([r for r in have if r not in drop])
        k["all_review_ids"] = ids
        k["reviews"] = [r for r in dict.fromkeys([str(x) for x in (k.get("reviews") or [])] + new) if r not in drop]
        k["count"] = len(ids)
        bp = {}
        for rid in ids:
            prod = (reviews.get(rid) or {}).get("product") or "(상품 미상)"
            bp[prod] = bp.get(prod, 0) + 1
        k["by_product"] = [{"product": x, "count": n} for x, n in sorted(bp.items(), key=lambda t: -t[1])]
        samp = [s for s in (k.get("review_samples") or []) if str(s.get("review_id")) not in drop]
        for rid in new[:max(0, MAX_SAMPLES - len(samp))]:
            r = reviews.get(rid) or {}
            samp.append({"review_id": rid, "rating": r.get("rating"), "date": r.get("date"),
                         "text": r.get("text") or "", "product": r.get("product") or "",
                         "is_set": bool(r.get("is_set"))})
        k["review_samples"] = samp
    if added or removed:
        bak = kpath.with_suffix(".json.bak_uncov")
        if not bak.is_file():
            shutil.copy2(kpath, bak)
        kpath.write_text(json.dumps(kdata, ensure_ascii=False, indent=2), encoding="utf-8")
    eprint(f"[DONE] keywords.json 반영 +{added}건 · 재검증 탈락 제거 -{removed}건")


if __name__ == "__main__":
    main()
