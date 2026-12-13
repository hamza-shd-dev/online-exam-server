# Measured results

Every value below is **mean ± 95 % confidence half-width** over the repetitions shown in the `reps` column (Student-t). Raw data: `results/<EXP>/runs.csv` (one row per run) and `results/<EXP>/raw/` (per-request CSVs, server metrics, tcp_states, ss/nstat, pcaps).

**Test machine:** `{"platform": "Windows-11-10.0.26200-SP0", "python": "3.12.10", "machine": "AMD64", "processor": "Intel64 Family 6 Model 142 Stepping 12, GenuineIntel", "cpu_count": 8, "ram_gb": 17.0, "ephemeral_ports": "start 49152, count 16384"}`

## E1: Concurrency models (SAVE every 5 s = 6x real rate)

| model | clients | reps | login_p95_ms | save_p50_ms | save_p99_ms | submit_p99_ms | save_throughput_per_s | srv_mean_cpu_pct | srv_peak_rss_mb | srv_peak_threads | srv_peak_fds | jain_save_all | students_failed | lost_answers |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| threaded | 100.0 | 5 | 35.1 ± 1.13 | 16.0 ± 0.441 | 29.5 ± 0.525 | 21.0 ± 1.12 | 24.3 ± 0.272 | 5.04 ± 0.398 | 35.0 ± 0.204 | 103.0 | 701.6 ± 1.666 | 0.988 ± 0.002 | 0 | 0 |
| async | 100.0 | 5 | 36.6 ± 1.239 | 16.7 ± 0.159 | 31.0 ± 1.23 | 23.6 ± 1.937 | 24.3 ± 0.272 | 7.84 ± 0.379 | 39.3 ± 0.534 | 3 | 309.8 ± 1.039 | 0.988 ± 0.002 | 0 | 0 |
| threaded | 500.0 | 5 | 36.2 ± 1.194 | 15.9 ± 0.051 | 30.4 ± 1.807 | 38.3 ± 13.3 | 121.5 ± 0.5 | 19.6 ± 0.787 | 49.3 ± 0.162 | 503.0 | 2,707.2 ± 2.04 | 0.992 ± 0.001 | 0 | 0 |
| async | 500.0 | 5 | 37.4 ± 0.956 | 16.4 ± 0.135 | 37.2 ± 2.327 | 41.0 ± 8.824 | 121.5 ± 0.489 | 23.7 ± 1.485 | 70.5 ± 0.335 | 3 | 713.6 ± 2.42 | 0.991 ± 0.002 | 0 | 0 |
| threaded | 1000.0 | 5 | 39.9 ± 3.677 | 16.4 ± 0.031 | 86.0 ± 19.2 | 109.3 ± 30.5 | 242.8 ± 0.671 | 47.8 ± 1.714 | 67.1 ± 0.142 | 1,003.0 | 5,218.6 ± 7.978 | 0.964 ± 0.011 | 0 | 0 |
| async | 1000.0 | 5 | 68.9 ± 37.4 | 17.4 ± 0.175 | 78.3 ± 20.3 | 92.4 ± 24.2 | 242.8 ± 0.671 | 43.9 ± 3.196 | 109.3 ± 0.226 | 3 | 1,221.8 ± 5.648 | 0.966 ± 0.012 | 0 | 0 |
| threaded | 2000.0 | 5 | 119.2 ± 15.7 | 24.1 ± 1.79 | 684.8 ± 335.4 | 830.4 ± 412.3 | 485.6 ± 0.678 | 109.3 ± 7.993 | 100.5 ± 0.142 | 2,003.0 | 10,325.6 ± 204.0 | 0.886 ± 0.03 | 0 | 0 |
| async | 2000.0 | 5 | 3,069.8 ± 1,037.5 | 27.2 ± 3.695 | 331.9 ± 127.3 | 359.3 ± 130.7 | 474.4 ± 3.551 | 70.4 ± 3.734 | 185.7 ± 0.53 | 3 | 2,276.2 ± 54.7 | 0.933 ± 0.018 | 0 | 0 |

## E2: Login burst vs listen backlog (Windows host)

| arrival | window | backlog | reps | login_p50_ms | login_p95_ms | login_p99_ms | login_max_ms | connect_setup_over_900ms | connect_failures | login_failure_rate |
|---|---|---|---|---|---|---|---|---|---|---|
| burst | 0.0 | 16.0 | 5 | 2,036.8 ± 266.8 | 3,224.5 ± 307.9 | 3,818.2 ± 360.2 | 4,344.4 ± 341.4 | 1,526.4 ± 225.0 | 442.8 ± 31.6 | 0 |
| burst | 0.0 | 128.0 | 5 | 2,102.2 ± 335.1 | 2,722.8 ± 331.9 | 3,212.2 ± 378.5 | 3,550.1 ± 203.5 | 1,622.0 ± 160.0 | 324.0 ± 102.9 | 0 |
| burst | 0.0 | 1024.0 | 5 | 2,160.3 ± 183.5 | 2,627.3 ± 230.8 | 3,076.4 ± 170.2 | 3,270.4 ± 173.6 | 1,838.0 ± 71.5 | 174.2 ± 83.8 | 0 |
| uniform | 10.0 | 16.0 | 5 | 33.2 ± 0.756 | 51.1 ± 4.669 | 69.8 ± 12.3 | 105.4 ± 41.9 | 0 | 0 | 0 |
| uniform | 10.0 | 128.0 | 5 | 32.3 ± 1.201 | 48.8 ± 1.071 | 61.1 ± 5.857 | 80.8 ± 18.7 | 0 | 0.2 ± 0.555 | 0 |
| uniform | 10.0 | 1024.0 | 5 | 33.0 ± 0.838 | 49.8 ± 2.619 | 62.4 ± 2.823 | 86.4 ± 10.7 | 0 | 0 | 0 |
| uniform | 60.0 | 16.0 | 5 | 23.3 ± 0.58 | 33.1 ± 0.456 | 40.7 ± 0.649 | 88.2 ± 28.8 | 0 | 0 | 0 |
| uniform | 60.0 | 128.0 | 5 | 23.2 ± 1.01 | 33.7 ± 1.177 | 41.8 ± 1.733 | 66.5 ± 18.9 | 0 | 0 | 0 |
| uniform | 60.0 | 1024.0 | 5 | 23.4 ± 0.483 | 34.2 ± 1.04 | 41.9 ± 1.261 | 94.6 ± 26.2 | 0 | 0 | 0 |

## E3: Deadline spike: 2,000 final SAVE + SUBMIT in 5 s

| durability | nodelay | reps | submit_p50_ms | submit_p95_ms | submit_p99_ms | submit_max_ms | spike_all_acked_within_s | jain_submit_latency | srv_commits | lost_submissions | lost_answers |
|---|---|---|---|---|---|---|---|---|---|---|---|
| per-save | 1.0 | 5 | 2,919.1 ± 324.6 | 5,283.3 ± 1,130.3 | 7,639.6 ± 1,961.4 | 10,964.8 ± 2,327.9 | 16.2 ± 1.63 | 0.809 ± 0.043 | 6,044.0 ± 6.51 | 0 | 0 |
| per-save | 0.0 | 5 | 3,008.8 ± 313.5 | 6,047.2 ± 680.4 | 9,253.8 ± 908.4 | 12,239.2 ± 1,179.1 | 16.6 ± 0.55 | 0.777 ± 0.008 | 6,044.0 ± 7.239 | 0 | 0 |
| group | 1.0 | 5 | 370.7 ± 141.1 | 551.7 ± 131.3 | 617.4 ± 136.4 | 694.1 ± 141.2 | 5.474 ± 0.261 | 0.855 ± 0.088 | 569.0 ± 40.4 | 0 | 0 |
| group | 0.0 | 5 | 334.6 ± 230.2 | 487.6 ± 311.7 | 557.9 ± 350.9 | 659.7 ± 424.6 | 5.432 ± 0.313 | 0.862 ± 0.112 | 614.4 ± 136.2 | 0 | 0 |
| unsafe | 1.0 | 5 | 239.5 ± 212.7 | 417.6 ± 507.6 | 521.2 ± 697.5 | 668.9 ± 980.2 | 5.396 ± 0.659 | 0.877 ± 0.088 | 598.8 ± 31.2 | 0 | 0 |
| unsafe | 0.0 | 5 | 222.2 ± 37.2 | 354.8 ± 58.3 | 401.8 ± 70.6 | 476.9 ± 82.1 | 5.244 ± 0.198 | 0.856 ± 0.103 | 574.4 ± 34.8 | 0 | 0 |

## E4: Persistent vs per-request connections (Windows)

| mode | reps | connections_per_s | peak_tw_client | peak_tw_server | connect_failures | save_p50_ms | save_p99_ms | tw_drain_s_after_run | students_failed |
|---|---|---|---|---|---|---|---|---|---|
| persistent | 3 | 5 | 201.0 | 0 | 0 | 19.1 ± 0.174 | 46.8 ± 6.929 | 120.4 ± 2.737 | 0 |
| per_request | 3 | 392.3 | 14,892.7 ± 2.869 | 0 | 800.0 | 488.9 ± 153.7 | 728.1 ± 135.7 | 115.4 ± 1.745 | 200.0 |
| per_request_srvclose | 3 | 399.1 ± 0.759 | 9.667 ± 6.252 | 14,191.7 ± 2,983.4 | 0 | 154.0 ± 120.6 | 523.5 ± 81.5 | 119.8 ± 3.795 | 0 |

## E5: Disconnects + server crash/restart (1,000 students)

| model | reps | acked_answers_checked | lost_answers | wrong_content | lost_submissions | duplicate_rows | timer_problems | reconnects | students_reconnected_after_crash | recovery_p50_s | recovery_p95_s | recovery_p100_s | students_failed |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| threaded | 5 | 10,453.2 ± 62.2 | 0 | 0 | 0 | 0 | 0 | 1,084.6 ± 7.783 | 1,000.0 | 0.758 ± 0.109 | 2.03 ± 0.4 | 4.284 ± 2.429 | 0 |
| async | 5 | 10,456.0 ± 53.3 | 0 | 0 | 0 | 0 | 0 | 1,084.6 ± 6.946 | 1,000.0 | 0.88 ± 0.216 | 2.388 ± 0.318 | 4.454 ± 2.022 | 0 |

## E6: Heterogeneous groups, app-level delay (Windows)

| model | idle_timeout | reps | save_p95_ms_campus | save_p95_ms_broadband | save_p95_ms_mobile | jain_save_campus | jain_save_mobile | jain_save_all | silent_detect_mean_s | silent_detect_max_s | students_failed |
|---|---|---|---|---|---|---|---|---|---|---|---|
| async | 30.0 | 5 | 37.1 ± 5.679 | 45.8 ± 2.38 | 158.1 ± 2.143 | 0.985 ± 0.001 | 0.997 | 0.543 ± 0.01 | 27.0 ± 0.423 | 29.7 ± 0.704 | 0 |
| async | 75.0 | 5 | 33.6 ± 2.995 | 44.8 ± 1.669 | 158.8 ± 1.276 | 0.987 ± 0.003 | 0.998 | 0.54 ± 0.006 | 72.3 ± 0.985 | 74.9 ± 0.1 | 0 |

## E7: Slow clients and NAT side effects (1,000 legit students)

| case | reps | login_failure_rate | login_p95_ms | login_max_ms | students_failed | busy | rate_limited | attacker_peak_held | srv_read_timeouts |
|---|---|---|---|---|---|---|---|---|---|
| baseline | 5 | 0 | 38.8 ± 1.189 | 120.0 ± 116.6 | 0 | 0 | 0 | – | 0 |
| slow_weak | 5 | 0.261 ± 0.042 | 10,185.8 ± 596.2 | 14,280.7 ± 563.8 | 260.8 ± 41.6 | 2.6 ± 2.42 | 0 | 2,900.0 | 0 |
| slow_defended | 5 | 0 | 30.2 ± 4.477 | 176.3 ± 18.5 | 0 | 0 | 0 | 1,617.0 ± 661.5 | 1,500.0 |
| nat_strict | 5 | 0.831 ± 0.002 | 12,529.6 ± 114.2 | 14,278.7 ± 647.0 | 830.6 ± 1.883 | 0.8 ± 1.039 | 345.6 ± 6.946 | – | 0 |

## E8: TCP_NODELAY x write pattern

| nodelay | split_writes | reps | save_p50_ms | save_p95_ms | save_p99_ms |
|---|---|---|---|---|---|
| 1.0 | 0.0 | 5 | 18.7 ± 0.207 | 29.2 ± 1.936 | 38.6 ± 8.068 |
| 1.0 | 1.0 | 5 | 20.2 ± 0.12 | 35.0 ± 0.626 | 41.8 ± 2.675 |
| 0.0 | 0.0 | 5 | 18.8 ± 0.121 | 29.0 ± 1.25 | 37.7 ± 3.997 |
| 0.0 | 1.0 | 5 | 20.1 ± 0.105 | 34.7 ± 0.298 | 41.3 ± 0.8 |

## LAB_E2: LAB (Linux): backlog / somaxconn, 2,000 logins

| somaxconn | backlog | arrival | reps | login_p95_ms | login_max_ms | connect_setup_over_900ms | k_TcpExtListenOverflows | k_TcpExtListenDrops | k_client_TcpExtTCPSynRetrans | connect_failures |
|---|---|---|---|---|---|---|---|---|---|---|
| 128.0 | 128.0 | burst | 5 | 7,411.2 ± 5,598.0 | 9,714.1 ± 8,189.4 | 1,326.6 ± 142.3 | 6,588.8 ± 804.0 | 6,588.8 ± 804.0 | 2,248.6 ± 420.7 | 0 |
| 128.0 | 128.0 | uniform10 | 5 | 568.9 ± 171.4 | 785.0 ± 209.1 | 0 | 0 | 0 | 0 | 0 |
| 4096.0 | 128.0 | burst | 5 | 7,739.8 ± 5,459.0 | 11,547.6 ± 7,875.9 | 1,288.2 ± 23.5 | 6,507.2 ± 488.0 | 6,507.2 ± 488.0 | 2,049.4 ± 345.5 | 0 |
| 4096.0 | 128.0 | uniform10 | 5 | 640.9 ± 292.0 | 880.8 ± 339.0 | 0 | 0 | 0 | 0 | 0 |
| 4096.0 | 4096.0 | burst | 5 | 5,676.8 ± 3,537.4 | 6,612.5 ± 5,916.0 | 0 | 0 | 0 | 0 | 0 |
| 4096.0 | 4096.0 | uniform10 | 5 | 588.2 ± 247.2 | 830.0 ± 356.5 | 0 | 0 | 0 | 0 | 0 |

## LAB_E4: LAB (Linux): TIME_WAIT and tcp_fin_timeout

| closer | fin_timeout | reps | tw_client_at_end | tw_server_at_end | tw_drain_s | connect_failures | save_p50_ms |
|---|---|---|---|---|---|---|---|
| client | 60.0 | 3 | 11,970.3 ± 103.3 | 0 | 63.2 ± 0.574 | 0 | 188.9 ± 778.4 |
| client | 10.0 | 3 | 11,972.7 ± 91.1 | 0 | 63.6 ± 1.083 | 0 | 192.3 ± 790.9 |
| server | 60.0 | 3 | 2,155.3 ± 1,347.4 | 8,695.0 ± 1,482.9 | 63.4 ± 2.865 | 0 | 168.5 ± 684.6 |
| server | 10.0 | 3 | 1,904.7 ± 650.3 | 8,898.3 ± 1,282.8 | 61.5 ± 1.413 | 0 | 189.4 ± 773.7 |

## LAB_E6: LAB (Linux): campus/broadband/mobile with tc netem

| model | reps | campus_save_p95_ms | broadband_save_p95_ms | mobile_save_p95_ms | mobile_paper_p95_ms | campus_jain | mobile_jain | mobile_retries | mobile_failed |
|---|---|---|---|---|---|---|---|---|---|
| threaded | 5 | 11.9 ± 0.835 | 38.0 ± 0.684 | 198.4 ± 5.102 | 311.7 ± 160.4 | 0.987 ± 0.01 | 0.968 ± 0.007 | 0 | 0 |
| async | 5 | 11.9 ± 0.675 | 37.9 ± 0.725 | 194.5 ± 2.841 | 240.2 ± 126.8 | 0.996 ± 0.001 | 0.957 ± 0.015 | 0 | 0 |

## LAB_DEADPEER: LAB (Linux): dead-peer detection

| detector | reps | detection_s |
|---|---|---|
| heartbeat | 5 | 21.4 ± 0.351 |
| keepalive | 5 | 16.4 ± 0.633 |

## LAB_E7: LAB (Linux): SYN flood and SYN cookies

| flood | syncookies | reps | login_failure_rate | login_p95_ms | connect_setup_p99_ms | connect_setup_over_900ms | k_TcpExtSyncookiesSent | k_TcpExtListenDrops | k_TcpExtTCPReqQFullDrop |
|---|---|---|---|---|---|---|---|---|---|
| 0.0 | 1.0 | 5 | 0 | 20.3 ± 3.952 | 3.382 ± 0.308 | 0 | 0 | 0 | 0 |
| 1.0 | 0.0 | 5 | 0 | 39,744.5 ± 20.7 | 19,590.8 ± 4.556 | 481.8 ± 5.51 | 0 | 405,452.0 ± 14,109.9 | 0 |
| 1.0 | 1.0 | 5 | 0 | 26.7 ± 44.3 | 3.018 ± 3.904 | 0 | 444,000.6 ± 62,768.3 | 35.4 ± 44.7 | 0 |

## LAB_NAGLE: LAB (Linux): TCP_NODELAY x write pattern on a 4 ms RTT link

| nodelay | split_writes | reps | save_p50_ms | save_p95_ms | save_p99_ms |
|---|---|---|---|---|---|
| 1.0 | 0.0 | 5 | 8.414 ± 0.434 | 10.7 ± 0.389 | 12.3 ± 0.503 |
| 1.0 | 1.0 | 5 | 8.564 ± 0.47 | 10.9 ± 0.3 | 12.4 ± 0.507 |
| 0.0 | 0.0 | 5 | 8.734 ± 0.396 | 11.0 ± 0.176 | 12.5 ± 0.343 |
| 0.0 | 1.0 | 5 | 55.8 ± 0.171 | 60.1 ± 0.292 | 62.3 ± 0.341 |

## LAB_E8: LAB (Linux): 1 MB paper download, buffers and congestion control

| cc | sndbuf | reps | mobile_paper_p50_ms | mobile_paper_p95_ms | broadband_paper_p50_ms | broadband_paper_p95_ms |
|---|---|---|---|---|---|---|
| cubic | 16384.0 | 5 | 8,563.6 ± 1,759.8 | 13,801.6 ± 3,301.5 | 1,073.8 ± 15.3 | 1,107.8 ± 30.6 |
| cubic | 65536.0 | 5 | 7,517.2 ± 1,758.8 | 10,772.7 ± 1,421.9 | 964.3 ± 12.2 | 1,095.7 ± 214.3 |
| cubic | 0.0 | 5 | 8,595.9 ± 2,645.1 | 10,945.8 ± 2,136.4 | 953.5 ± 12.7 | 964.1 ± 13.8 |
| reno | 16384.0 | 5 | 10,768.3 ± 1,072.2 | 13,785.5 ± 2,184.2 | 1,065.2 ± 16.9 | 1,087.1 ± 31.3 |
| reno | 65536.0 | 5 | 8,584.5 ± 1,355.8 | 13,556.4 ± 3,197.0 | 959.5 ± 17.3 | 970.5 ± 18.1 |
| reno | 0.0 | 5 | 9,813.1 ± 1,824.0 | 14,436.5 ± 3,844.1 | 955.5 ± 14.8 | 968.1 ± 15.6 |
