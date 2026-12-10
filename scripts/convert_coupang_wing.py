"""convert_coupang_wing.py — 쿠팡 WING(판매자센터) 상품평 CSV → convert_coupang.py 입력 형식 변환
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
2026-11: 쿠팡이 리뷰 추출 확장프로그램을 막아(HTTP 403) 제품별 CSV 를 받을 수 없게 됐다.
대신 WING 상품평 관리에서 내려받은 전체 CSV(컬럼: 노출상품ID/노출상품명/등록일/별점/옵션ID/
작성자/코멘트)를 쓴다. 이 파일을 기존 제품별 CSV 8컬럼 형식으로 쪼개 저장하면
convert_coupang.py → run_coupang_classify.py → merge_smartstore.py 가 그대로 동작한다.

WING 파일과 기존 추출기 파일의 차이(여기서 흡수):
  - 다른 브랜드(닥터맨즈·빌바·와이브닝 등) 상품평이 섞여 있음 → 슬룸 상품만 남긴다.
  - 리뷰 고유 ID 가 없음 → (상품ID|옵션ID|등록일|작성자|별점|코멘트) 해시로 안정적인 ID 생성
    (같은 내용이 여러 줄이면 등장 순번을 붙여 구분). 작성자는 해시에만 쓰고 저장하지 않는다.
  - 등록일만 있고 시각 없음 → 00:00:00.
  - 본문 없음 표기 "등록된 내용이 없습니다." / "[상품평 이미지 N건]" → 빈 본문(별점만 리뷰).
  - 상품명이 옵션까지 붙은 판매 제목 → 파일명(=상품명)을 캐노니컬 상품명으로 바로 정한다
    (patch_coupang_product_names.py 의 파일명 매핑을 거치지 않아도 되도록).

사용:
  python scripts/convert_coupang_wing.py --input "쿠팡 리뷰 분류 필요/2026-10/wing_reviews_all_2026-11-06.csv" \
      --outdir "data/raw/쿠팡_WING_분할/2026-10"
  python scripts/convert_coupang.py --indir "data/raw/쿠팡_WING_분할/2026-10" --months 2026-10
"""
import argparse
import hashlib
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# (정규식, 캐노니컬명) — 위에서부터 먼저 걸리는 것을 채택(구체적인 것 먼저).
#   patch_smartstore_product_names.RULES_ORDERED 기준 + 쿠팡 판매 제목 전용 규칙.
RULES = [
    (re.compile(r"전용\s*케이블|충전\s*케이블"), "케이블"),
    (re.compile(r"USB.*충전.*어댑터|충전기"), "어댑터"),
    (re.compile(r"목베개\s*커버|전용\s*커버"), "목베개 커버"),
    (re.compile(r"목베개플러스|목베개\s*플러스"), "목베개 플러스"),
    (re.compile(r"목\s*마사지\s*베개\s*V2|목마사지베개\s*V2"), "목 마사지 베개 V2"),
    (re.compile(r"팔꿈치.*연장\s*벨트"), "팔꿈치 마사지기 연장벨트"),
    (re.compile(r"팔꿈치(\s*전완근)?\s*마사지기|엘보케어"), "팔꿈치 마사지기"),  # 11월 신규 판매제목 "팔꿈치 전완근 마사지기"
    (re.compile(r"허리편한케어\s*마스터"), "복부 순환 마스터 프리미엄 복부 마사지기"),  # 8월 개명(사용자 확인)
    (re.compile(r"허리편한케어\s*V2|허리편한케어V2"), "허리편한케어 V2"),
    (re.compile(r"허리편한케어\s*V1|허리편한케어V1|허리편한케어\s*공기압\s*에어리프트"), "허리편한케어 V1"),
    (re.compile(r"허리베개\s*프로"), "허리베개 프로"),
    (re.compile(r"허리베개"), "허리베개"),
    (re.compile(r"손편한케어"), "손편한케어"),
    (re.compile(r"넥숄더\s*프로"), "넥숄더 프로"),
    (re.compile(r"넥숄더\s*힐링케어\s*V2|넥숄더힐링케어\s*V2"), "넥숄더 힐링케어 V2"),
    (re.compile(r"넥숄더\s*힐링케어"), "넥숄더 힐링케어"),
    (re.compile(r"목편한케어\s*플라잉"), "목편한케어 플라잉"),
    (re.compile(r"목편한케어|목편한\s*케어"), "목편한케어"),
    (re.compile(r"종아리편한케어"), "종아리편한케어"),
    (re.compile(r"코어\s*요추\s*벨트"), "코어 요추벨트"),
    (re.compile(r"골반.*마사지기|골반케어"), "골반 마사지기"),
    (re.compile(r"바디\s*풀고컷|바디풀고컷"), "바디 풀고컷"),
    (re.compile(r"눈편한케어"), "눈편한케어"),
    (re.compile(r"발편한케어"), "발편한케어 V1"),
    (re.compile(r"하루끝차"), "하루끝차"),
    (re.compile(r"목베개"), "목베개"),   # 스트레칭 목베개·메모리폼 목베개 = 같은 제품(2026-10-21 사용자 확인)
]

EMPTY_RE = re.compile(r"^\s*(등록된 내용이 없습니다\.?|\[상품평 이미지 \d+건\])?\s*$")
IMAGE_RE = re.compile(r"\[상품평 이미지 \d+건\]")


def resolve(title: str):
    t = re.sub(r"^\[슬룸 정품\]\s*", "", str(title or "")).strip()
    for pat, canon in RULES:
        if pat.search(t):
            return canon
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="WING 상품평 CSV")
    ap.add_argument("--outdir", required=True, help="제품별 CSV 저장 폴더(gitignore 경로 권장)")
    args = ap.parse_args()

    df = pd.read_csv(args.input, dtype=str, encoding="utf-8-sig", keep_default_na=False)
    need = {"노출상품ID", "노출상품명", "등록일", "별점", "옵션ID", "작성자", "코멘트"}
    miss = need - set(df.columns)
    if miss:
        print(f"[ERROR] WING CSV 컬럼 누락: {sorted(miss)}", file=sys.stderr)
        sys.exit(1)

    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.csv"):
        old.unlink()

    by_prod = defaultdict(list)
    other = Counter()
    unmatched = Counter()
    seen = Counter()
    for _, r in df.iterrows():
        title = r["노출상품명"]
        canon = resolve(title)
        if canon is None:
            (unmatched if "슬룸" in title else other)[title[:40]] += 1
            continue
        date = str(r["등록일"]).strip().rstrip(".").replace(".", "-")
        raw = str(r["코멘트"] or "")
        body = "" if EMPTY_RE.match(raw) else IMAGE_RE.sub("", raw).strip()
        key = "|".join([r["노출상품ID"], r["옵션ID"], date, r["작성자"], r["별점"], raw])
        seen[key] += 1
        rid = "w" + hashlib.sha1(f"{key}|{seen[key]}".encode("utf-8")).hexdigest()[:14]
        by_prod[canon].append({
            "No.": len(by_prod[canon]) + 1,
            "ReviewId": rid,
            "Stars": r["별점"],
            "Date/Author/Shop": f"{date} 00:00:00 | - | 판매자: WING",
            "Option Name": re.sub(r"^\[슬룸 정품\]\s*", "", title)[:200],
            "Review Content": body,
            "Image URLs": "wing-image" if IMAGE_RE.search(raw) else "",
            "Video URLs": "",
        })

    for canon, rows in sorted(by_prod.items(), key=lambda x: -len(x[1])):
        pd.DataFrame(rows).to_csv(out / f"{canon}.csv", index=False, encoding="utf-8-sig")
        print(f"  {canon}: {len(rows)}건")
    total = sum(len(v) for v in by_prod.values())
    print(f"[OK] 슬룸 {total}건 → {out} ({len(by_prod)}개 상품)")
    if other:
        print(f"  다른 브랜드 제외 {sum(other.values())}건: " + ", ".join(f"{k}({v})" for k, v in other.most_common()))
    if unmatched:
        print(f"  [주의] 슬룸인데 매핑 규칙에 없는 상품 {sum(unmatched.values())}건 — RULES 에 추가 필요: "
              + ", ".join(f"{k}({v})" for k, v in unmatched.most_common()))


if __name__ == "__main__":
    main()
