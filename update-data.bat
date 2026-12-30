@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 ( echo [ERROR] Python not found. & pause & exit /b 1 )
where git >nul 2>&1
if errorlevel 1 ( echo [ERROR] Git not found. & pause & exit /b 1 )

:: Claude Code CLI 응답 확인 — AI 정제가 전부 Claude에 의존하므로 없으면 중단(반제품 배포 방지)
echo  Claude 연결 확인 중...
call claude -p "ping" --model sonnet <nul >nul 2>&1
if errorlevel 1 (
  echo.
  echo  [ERROR] Claude Code CLI 응답 없음 - 로그인 또는 세션 한도를 확인하세요.
  echo          해결: 명령 프롬프트에서 'claude' 실행 후 브라우저 로그인, 또는 한도 리셋 대기.
  pause
  exit /b 1
)

:: Python이 대화형 메뉴 + 선택 처리 전담
:: 메뉴/입력 = stderr(화면), 결과 KEY=VALUE = stdout(파일)
python scripts\interactive_select.py > "%TEMP%\crema_sel.tmp"
if errorlevel 1 ( echo. & echo [FAILED] & pause & exit /b 1 )

:: 결과 파싱
set "BRAND=" & set "MONTH=" & set "CSV=" & set "PREV_FLAG=" & set "RECLASS_FLAG=" & set "ANON_OUT="

for /f "usebackq tokens=1,* delims==" %%A in ("%TEMP%\crema_sel.tmp") do (
  if "%%A"=="BRAND"         set "BRAND=%%B"
  if "%%A"=="MONTH"         set "MONTH=%%B"
  if "%%A"=="CSV"           set "CSV=%%B"
  if "%%A"=="PREV_FLAG"     set "PREV_FLAG=%%B"
  if "%%A"=="RECLASS_FLAG"  set "RECLASS_FLAG=%%B"
  if "%%A"=="ANON_OUT"      set "ANON_OUT=%%B"
)

if "!BRAND!"=="" ( echo [ERROR] 선택 값 없음. & pause & exit /b 1 )

:: 모든 AI 호출은 scripts\quota_retry.py 로 감싼다 — Claude 세션 한도 도달 시
:: 리셋시각까지 자동 대기 후 재개한다(무인). 각 스크립트는 자체 진행 마커로 이어받기를 지원한다.
echo.
echo  AI 엔진: Claude Code CLI

:: 데이터 처리 (RECLASS_FLAG로 AI 정밀 분류 포함 - 오래 걸릴 수 있음)
python scripts\quota_retry.py -- python scripts\process_data.py ^
  --brand "!BRAND!" ^
  --month "!MONTH!" ^
  --input "!CSV!" ^
  !PREV_FLAG! ^
  !RECLASS_FLAG!

if errorlevel 1 ( echo. & echo [ERROR] 데이터 처리 실패. & pause & exit /b 1 )

:: [3.5/4] AI 정밀 보정 (의심 키워드 재검증)
echo.
echo  [3.5/4] AI 정밀 보정 중 - 의심 키워드 재검증...
python scripts\quota_retry.py -- python scripts\reverify_suspect.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] 의심 키워드 재검증 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [3.6/4] 구매경험 VOC 감성 데이터 (PVOC 토픽별 칭찬/불만)
echo.
echo  [3.6/4] 구매경험 VOC 감성 데이터 생성 중...
python scripts\quota_retry.py -- python scripts\classify_pvoc_intent.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] PVOC 감성 분류 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [3.7/4] PVOC 의도 재검증 (부정 거짓양성 완화)
echo.
echo  [3.7/4] PVOC 의도 재검증 중 - 부정 거짓양성 완화...
python scripts\quota_retry.py -- python scripts\reverify_pvoc_intent.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] PVOC 의도 재검증 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [3.9/4] Taxonomy 미분류 AI 분류 제안 (검토형)
echo.
echo  [3.9/4] Taxonomy 미분류 AI 분류 제안 생성 중...
python scripts\quota_retry.py -- python scripts\classify_unclassified.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] Taxonomy 미분류 분류 제안 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [3.95/4] 옵션 기반 상품 매핑 재라벨링 (사은품 제외 + 세트 분해 + 다중 귀속)
echo.
echo  [3.95/4] 상품 매핑(유의어/옵션) 재라벨링 중...
python scripts\patch_product_mapping.py --brand "!BRAND!" --months "!MONTH!" --apply --no-backup
if errorlevel 1 ( echo  [WARNING] 매핑 재라벨링 실패. 원본 유지하고 계속 진행합니다. )

:: 처리 결과
python scripts\show_result.py "!BRAND!" "!MONTH!" 2>nul

:: 익명화 CSV
echo.
echo  익명화 CSV 생성 중...
python scripts\anonymize_csv.py --input "!CSV!" --output "!ANON_OUT!"
if errorlevel 1 ( echo  [WARNING] 익명화 실패. 계속 진행합니다. )
:: [4/5] Claude 감성 정밀화 (엔진 무관 — Claude 전건 재판정 = 권위, 한도 자동 재시작)
::   대량이라 수 시간~하루 걸릴 수 있음. 세션 한도마다 quota_retry가 리셋시각까지 대기 후 자동 재개.
::   중단돼도 재실행 시 .sentiment_progress.json 이어받기 + 완료월 스킵.
echo.
echo  [4/5] Claude 감성 정밀화 중... (한도 시 자동 대기/재개 - 오래 걸릴 수 있음)
python scripts\quota_retry.py -- python scripts\recheck_sentiment.py --brand "!BRAND!" --months "!MONTH!" --full
if errorlevel 1 ( echo. & echo  [ERROR] 감성 정밀화 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: ※ 키워드 발굴(4.1~4.4)은 반드시 [4/5] 감성 재판정 "뒤"에 둔다.
::   process_data 출력 reviews.json 에는 sentiment 가 없어서(감성은 recheck 이후 채워짐)
::   감성 재판정 전에 돌리면 "미포착 0건"으로 후보 없이 끝난다(2026-09 확인: 전 0개 → 후 132개).

:: [4.1/5] 신규 키워드 후보 발굴 (부정 미포착 → 불만/개선)
echo.
echo  [4.1/5] 신규 키워드 후보 발굴 중 - 부정 미포착 리뷰 클러스터링...
python scripts\quota_retry.py -- python scripts\discover_keywords.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] 신규 키워드 후보 발굴 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [4.2/5] 신규 칭찬 키워드 후보 발굴 (긍정 미포착)
echo.
echo  [4.2/5] 신규 칭찬 키워드 후보 발굴 중 - 긍정 미포착 리뷰 클러스터링...
python scripts\quota_retry.py -- python scripts\discover_praise_keywords.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] 칭찬 키워드 후보 발굴 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [4.3/5] 후보 통합 (불만·개선·칭찬) - 유사 항목 병합 + 기존/전월 키워드 이름 재사용 (2026-11)
::   AI 발굴 후보는 같은 주제가 쪼개지고 매달 이름이 달라져 전월 비교가 깨짐 -> 기존 이름으로 흡수
echo.
echo  [4.3/5] 후보 통합 중 - 유사 항목 병합 + 기존 키워드 이름 재사용...
python scripts\quota_retry.py -- python scripts\consolidate_candidates.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] 칭찬 후보 통합 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [4.4/5] 신규 키워드 후보 일괄 채택 (불만/개선/칭찬 전부 keywords.json에 반영)
echo.
echo  [4.4/5] 신규 키워드 후보 일괄 채택 중...
python scripts\merge_discovered_keywords.py --brand "!BRAND!" --months "!MONTH!"

:: [4.45/5] 키워드 미포착 본문 리뷰 -> 기존 키워드로 AI 분류 (2026-11)
::   본문 리뷰의 상당수가 어느 키워드에도 안 들어가던 문제(2026-10: 433건). 새 키워드는 만들지 않음
echo.
echo  [4.45/5] 키워드 미포착 리뷰 분류 중 - 기존 키워드로만 배정...
python scripts\quota_retry.py -- python scripts\classify_uncovered_reviews.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] 미포착 리뷰 분류 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [4.46/5] 구매경험 VOC / 제품경험 토픽 AI 분류 + 재검증 + 신규 토픽 (2026-11)
::   단어 매칭만으로는 본문 리뷰 상당수가 빠져서(2026-10: 1,200건 중 326건) 전체 리뷰를 AI 로 분류
echo.
echo  [4.46/5] 구매경험 VOC / 제품경험 토픽 분류 중 - 전체 리뷰 AI 분류 + 재검증...
python scripts\quota_retry.py -- python scripts\classify_topics.py --brand "!BRAND!" --month "!MONTH!" --batch 25
if errorlevel 1 ( echo. & echo  [ERROR] 토픽 분류 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [4.47~4.49/5] 전월 대비 신규·급증 판정 (2026-12) - 키워드가 모두 확정된 뒤, 이 순서대로
::   재집계(prev_recount.json) -> 전월 같은 주제 대조(같은 파일 갱신) -> 주제 묶음({월}/keyword_themes.json)
echo.
echo  [4.47/5] 신규 이름 키워드 전월 재집계 중...
python scripts\quota_retry.py -- python scripts\recount_prev_new.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] 전월 재집계 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

echo.
echo  [4.48/5] 전월 같은 주제 키워드 대조 중...
python scripts\quota_retry.py -- python scripts\match_prev_topics.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] 전월 주제 대조 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

echo.
echo  [4.49/5] 키워드 주제 묶음 생성 중...
python scripts\quota_retry.py -- python scripts\build_keyword_themes.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 ( echo. & echo  [ERROR] 주제 묶음 생성 실패 - Claude 연결/한도 확인 후 재실행. 배포 중단. & pause & exit /b 1 )

:: [4.5/5] 전월 KPI 재연결 (summary MoM + 상품 prev_*)
::   process_data 는 원본 prev CSV(정리·채널 병합 전) 기준으로 mom_* 를 계산해 틀린 값을 남긴다.
::   전월 summary.json / products.json 기준으로 다시 맞춘다(validate_data [5/5] 가 불일치를 FAIL 처리).
echo.
echo  [4.5/5] 전월 KPI 재연결 중...
python scripts\patch_relink_prev_month.py --brand "!BRAND!" --month "!MONTH!" --apply
if errorlevel 1 ( echo. & echo  [ERROR] 전월 KPI 재연결 실패. 배포 중단. & pause & exit /b 1 )

:: [5/5] 데이터 정합성 검증 (FAIL 시 푸시 중단 - 잘못된 데이터 배포 차단)
echo.
echo  [5/5] 데이터 정합성 검증 중...
python scripts\validate_data.py --brand "!BRAND!" --month "!MONTH!"
if errorlevel 1 (
  echo.
  echo  [중단] 데이터 정합성 검증 실패 - 위 [FAIL] 항목을 해결한 뒤 다시 실행하세요.
  echo  배포를 막았습니다. 잘못된 데이터가 대시보드에 올라가지 않습니다.
  pause
  exit /b 1
)

:: GitHub 푸시
echo.
echo  GitHub 푸시 중...
git add docs\data\ data\anonymized\ .gitignore scripts\
git commit -m "data: !BRAND! !MONTH! review update"
if errorlevel 1 ( echo  커밋할 변경 없음. & goto :done )

git push origin main
if errorlevel 1 ( echo [ERROR] Push 실패. upload.bat 먼저 실행하세요. & pause & exit /b 1 )

:done
echo.
echo  =============================================
echo   [OK] !BRAND! !MONTH! 업데이트 완료!
echo  =============================================
echo.
echo  Dashboard: https://lyrze.github.io/crema-review-dashboard/
echo.
pause
exit /b 0
