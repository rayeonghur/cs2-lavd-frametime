# 소스 구성

이 저장소에는 최종 보고서와 발표의 주요 결과를 만든 코드만 포함했습니다.

## scx_lavd 수정

`scx_lavd/BASE_COMMIT`의 sched-ext/scx 커밋에 `scx_lavd/patches/`의 패치를 번호 순서대로 적용합니다. 각 패치 첫머리에 변경 내용을 설명해 두었습니다.

| 패치 | 옵션 | 용도 |
| :-- | :-- | :-- |
| `0001-greedy-fix.patch` | `--greedy-fix` | 최종 결과 (`lavd_fix`) |
| `0002-wake-lat-fix.patch` | `--wake-lat-fix` | 최종 결과 (`lavd_fix`) |
| `0003-preempt-ipi.patch` | `--preempt-ipi` | 비교 실험 (`lavd_fixp`) |
| `0004-freq-wall-util.patch` | `--freq-wall-util` | 주파수 정책 실험 |
| `0005-freq-iowait-restore.patch` | `--freq-iowait-restore` | 주파수 정책 실험 |
| `0006-freq-sum-demand.patch` | `--freq-sum-demand` | 주파수 정책 실험 |
| `0007-freq-drop-ratelimit.patch` | `--freq-drop-ratelimit` | 주파수 정책 실험 |
| `0008-frame-boost.patch` | `--frame-boost-*` | 주파수 정책 실험 (0007 필요) |

## 측정

| 파일 | 내용 |
| :-- | :-- |
| `tools/env.sh` | 스크립트가 함께 쓰는 경로 설정 (`LAVD_BIN`, `TRACES`, `TRACEBOX`, `GREEDY_WL`) |
| `tools/cs2_batch.sh` | 여러 스케줄러 설정을 라운드마다 순서를 바꿔 번갈아 측정하는 배치 스크립트 |
| `tools/cs2_capture.sh` | 실행 1회 측정. MangoHud, perf stat, turbostat, Perfetto를 같은 구간에서 기록 |
| `tools/mango.sh` | MangoHud 기록 시작과 종료 제어 |
| `tools/scheds.conf` | 배치에서 비교한 스케줄러 설정 목록 |
| `tools/sched.cfg` | Perfetto trace 설정 |
| `tools/batch_check.py` | 실행별 작업량, PL1, nice, 부하 스레드 수 검사와 라운드 유효성 판정 |
| `tools/cs2_slice.py` | 스레드별 EEVDF slice 설정 (`cs2_batch.sh -R`, `@slice`) |
| `tools/trace_report.py` | 실행 1회의 프레임 분해 보고서 (`cs2_batch.sh`와 분석 스크립트가 사용) |
| `tools/lavd_samples.sh` | `scx_lavd --monitor-sched-samples` 수집 |
| `tools/framemark/framemark.c`, `build.sh`, `extract.py` | 화면 제출 시각을 기록하는 Vulkan 레이어와 기록 읽기 |
| `tools/greedy/greedy_wl.c`, `build.sh` | CPU 부하 프로세스(`wl_hog`)와 주기 태스크(`wl_sleeper`) |

## 분석

| 파일 | 내용 |
| :-- | :-- |
| `tools/analysis/slowframes.py`, `slowanalyze.py` | 단독 실행 지연 프레임을 원인별로 분해 |
| `tools/greedy/greedy_check.sh`, `greedy_report.py` | CS2 없이 greedy 판정 결함 재현 |
| `tools/analysis/lavd_samples.py` | 스케줄링 샘플의 스레드 그룹별 lat_cri와 greedy 비율 요약 |
| `tools/wake/run_wake_check.sh`, `latcri_peaks.py` | wake-up boost 누락 확인 (lat_cri 분포와 단독 효과 측정) |
| `tools/analysis/paired_runs.py` | 라운드별 짝 비교 |
| `tools/analysis/workload_per_frame.py` | 실행별 프레임당 명령어 수, IPC, CS2 CPU 사용률 |
| `tools/analysis/load_split.py` | 부하 trace에서 main, 렌더, GlobPool의 실행과 대기 시간 집계 |
| `tools/analysis/greedy_mech.py` | 부하 trace에서 선점 횟수와 대기 시간 집계 |

## 실제 측정과 달라진 점

정리하면서 다음을 바꾸었습니다. 스케줄링 동작에 영향을 주는 변경은 없습니다.

- **패치 분할:** 측정에 쓴 빌드는 모든 옵션이 들어 있는 하나의 작업 트리였습니다. 이를 기능별 패치로 나누었고, 보고서에 쓰지 않은 실험 옵션(`--oracle-prio-comm`)은 뺐습니다. 8개를 모두 적용한 결과는 측정에 쓴 코드에서 이 옵션만 빠진 것과 같습니다.
- **greedy 재현 스크립트:** 보고서의 결과는 upstream a730d683c를 수정 전후로 각각 빌드해 얻었습니다. 정리한 `greedy_check.sh`는 패치한 빌드 하나를 `--greedy-fix` 유무로 비교합니다.
- **측정 스크립트:** 주요 결과에 쓰지 않은 기능(디스크 대기 기록, 셰이더 캐시 제어, C-state·최대 클럭 제한, 온도·PL1 대기, 메모리 기록)을 뺐습니다. 경로는 저장소 기준으로 바꾸었습니다.
