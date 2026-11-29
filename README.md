# 가격 알림 봇 (코인 · 국내주식 · 미국주식 → Slack)

GitHub Actions에서 5분마다 무료로 실행됩니다.

## 알림 종류
| 알림 | 대상 | 설명 |
|---|---|---|
| 🎯 목표가 돌파/이탈 | 전체 | `above` / `below` 도달 시 1회. 0.5% 되돌아간 뒤 다시 도달하면 재알림 |
| 🚀🩸 급등·급락 | 코인 | 최근 N분간 ±X% (쿨다운 적용) |
| 🔺🔻 일간 등락 단계 | 주식 | 전일 대비 ±5/10/15/20% 단계 돌파 시 (장중에만) |
| 📊 거래량 급증 | 코인 | 직전 1시간 거래대금이 24시간 평균의 N배 |
| 📋 정기 리포트 | 전체 | 지정 시각에 시세 + 보유 수익률·평가손익 |
| ⚠️ 조회 실패 | 전체 | 3회 연속 실패 시 1회 |

## 설정 순서
1. **Slack 웹훅 만들기** — api.slack.com/apps → Create New App → From scratch → Incoming Webhooks 켜기 → Add New Webhook → 알림 받을 채널 선택 → URL 복사
2. **GitHub 저장소 만들기** — 새 저장소 `price-alert`를 **Public**으로 생성 (Public이어야 Actions 사용량 무제한 무료) 후 이 파일들 업로드
3. **Secret 등록** — 저장소 Settings → Secrets and variables → Actions → New repository secret
   - `SLACK_WEBHOOK_URL` : 1번에서 복사한 URL
   - `WATCHLIST` : `watchlist.example.yaml` 내용을 내 종목으로 수정해 통째로 붙여넣기
4. **테스트** — Actions 탭 → price-alert → Run workflow → mode `test` → 슬랙에 "연결 테스트 성공" + 리포트가 오면 완료

## 참고
- 종목 수정: Secret `WATCHLIST`만 고치면 됩니다 (코드 수정 불필요)
- 종목·평단·웹훅은 Secret에만 있어 공개 저장소여도 외부에 보이지 않습니다
- GitHub 스케줄은 몇 분씩 늦어질 수 있습니다 (초 단위 실시간 용도는 아님)
- 저장소에 60일간 커밋이 없으면 GitHub이 스케줄을 멈추고 메일을 보냅니다 → Actions 탭에서 Enable 한 번 누르면 재개
- 국내주식은 네이버 실시간 시세 사용, 실패 시 야후(약 20분 지연)로 대체
