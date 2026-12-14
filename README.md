# sched_ext LAVD를 통한 백그라운드 부하 속 Counter-Strike 2 프레임 시간 안정성 개선

**건국대학교 컴퓨터공학부 졸업프로젝트 결과물**입니다.

백그라운드 부하가 있을 때 Counter-Strike 2의 p99 프레임 시간을 줄이기 위해 sched_ext의 LAVD 스케줄러를 분석하고 수정한 소스 코드입니다.

## 구성

```
scx_lavd/
  BASE_COMMIT        패치를 적용할 sched-ext/scx 커밋
  patches/           scx_lavd 수정 사항 (기능별 패치 8개, 옵션은 모두 기본값에서 꺼져 있음)
tools/
  env.sh             스크립트가 함께 쓰는 경로 설정 (LAVD_BIN, TRACES 등)
  cs2_batch.sh       스케줄러 설정을 번갈아 실행하며 CS2 프레임 시간을 측정하는 배치 스크립트
  cs2_capture.sh     실행 1회 측정 (MangoHud, perf stat, turbostat, Perfetto)
  scheds.conf        배치에서 비교한 스케줄러 설정 목록
  batch_check.py     실행별 작업량, PL1, nice, 부하 스레드 수 검사
  framemark/         화면 제출 시각을 기록하는 Vulkan 레이어
  analysis/          지연 프레임 분해, 짝 비교, 부하 trace 분석
  greedy/            CPU 부하 프로세스와 CS2 없이 greedy 판정 결함을 재현하는 도구
  wake/              select_cpu 경로의 wake-up boost 누락 확인
```

파일별 설명은 `SOURCES.md`에 있습니다.

## scx_lavd 패치 적용

저장소 최상위에서 실행합니다. 패치는 번호 순서대로 적용합니다.

```sh
git clone https://github.com/sched-ext/scx.git
cd scx
git checkout $(cat ../scx_lavd/BASE_COMMIT)
for p in ../scx_lavd/patches/*.patch; do git apply "$p"; done
cargo build --release -p scx_lavd
```

최종 결과에 필요한 것은 0001과 0002뿐입니다. 0003부터는 비교 실험에 쓴 옵션이며, 0008은 0007에 의존합니다.

| 패치 | 옵션 | 내용 |
| :-- | :-- | :-- |
| 0001 | `--greedy-fix` | greedy 판정에서 태스크의 누적 서비스 시간을 누적 서비스 시간의 평균과 비교하고, 새 태스크를 평균값에서 시작 |
| 0002 | `--wake-lat-fix` | `select_cpu`에서 유휴 CPU로 바로 배치되는 깨어남에도 wake-up boost 적용 |
| 0003 | `--preempt-ipi` | 선점 시 대상 CPU에 IPI를 보내 다음 tick을 기다리지 않음 |
| 0004 | `--freq-wall-util` | 주파수 목표를 경과 시간 기준 사용률로 계산 |
| 0005 | `--freq-iowait-restore` | I/O 대기에서 깨어난 태스크에 잠들기 전의 주파수 요청 복구 |
| 0006 | `--freq-sum-demand` | CPU에 대기 중인 태스크들의 수요 합을 주파수 하한으로 사용 |
| 0007 | `--freq-drop-ratelimit` | 유휴 CPU의 주파수 하향 요청을 schedutil rate limit이 지난 뒤에만 전송 |
| 0008 | `--frame-boost-comm`, `--frame-boost-pct`, `--frame-boost-perf` | 처리 시간이 긴 프레임에서만 클럭을 높이는 프레임 부스트 (framemark 레이어 필요) |

최종 평가에 사용한 `lavd_fix` 설정은 `--performance --greedy-fix --wake-lat-fix`입니다.

## 측정 준비

1. 위 방법으로 `scx/`에 scx_lavd를 빌드합니다. 다른 위치의 빌드를 쓰려면 `LAVD_BIN`을 지정합니다.
2. `tools/framemark/build.sh`로 framemark 레이어를 빌드하고, CS2 실행 옵션에 `FRAMEMARK=1`을 추가합니다.
3. `tools/greedy/build.sh`로 CPU 부하 프로세스(`greedy_wl`)를 빌드합니다.
4. MangoHud의 `toggle_logging`을 `Shift_R+F9`로 설정합니다. 로그는 tmpfs에 저장하도록 설정하는 것을 권장합니다.
5. CPU 주파수 거버너를 schedutil로 설정합니다 (`intel_pstate` passive 모드).

측정 예시 (부하 8개 조건, `-k`로 지정한 키에 CS2 데모 재시작을 바인딩한 상태):

```sh
tools/greedy/greedy_wl hog 8 86400 &
tools/cs2_batch.sh -m clean -n 8 -d 60 -s eevdf,eevdf_nice10,lavd,lavd_fix -t load8 -w 12 -k F8 -R
python3 tools/analysis/paired_runs.py traces/batch_load8_clean_* lavd_fix-lavd,lavd_fix-eevdf
```

결과는 `traces/`에 저장됩니다 (`TRACES`로 변경 가능).

## 참고

- trace 분석에는 Perfetto의 `tracebox`와 `trace_processor_shell`이 필요합니다. `PATH`에 없으면 `~/.local/bin`에서 찾고, `TRACEBOX`와 `TRACE_PROCESSOR`로 경로를 지정할 수 있습니다.
- 측정 스크립트는 `sudo`로 스케줄러와 `perf`, `turbostat`을 실행합니다.
- CS2 데모 파일과 게임 파일, 측정 원본 데이터는 포함하지 않습니다.

## 라이선스

GPL-2.0입니다. scx_lavd 패치는 sched-ext/scx의 GPL-2.0을 따릅니다.
