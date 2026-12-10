# k8s-db-monitoring-lab · Kubernetes 위의 PostgreSQL HA + DBA 모니터링

**필명 `minidata`** · CloudNativePG 3노드 클러스터를 코드로 선언하고,
DBA가 실제로 조치해야 하는 10개 지점에 알람·런북·대시보드를 붙인 랩입니다.

```
manifests/cnpg-cluster.yaml          CloudNativePG PostgreSQL 3노드 HA (선언 1개)
monitoring/postgres-alerts.yaml      PrometheusRule 10종 (PromQL + Runbook)
monitoring/grafana-dba-dashboard.json Grafana 임포트용 DBA 대시보드 (패널 27개)
scripts/validate.py                  위 세 파일의 "계약"을 검사하는 검증기
```

이 랩이 답하려는 질문은 하나입니다.
**"쿠버네티스에서 DB를 운영한다면, 무엇을 선언하고 무엇을 감시하고, 알람이 울렸을 때
무엇을 먼저 보는가."** 매니페스트와 알람만 있고 런북이 없는 포트폴리오는
"설치는 해봤다"까지만 말해 줍니다. 그래서 여기서는 알람마다
*진단 SQL → 조치 → 확인*을 같은 파일의 주석과 annotation에 남겼습니다.

---

## 1. 저장소 구조

```
k8s-db-monitoring-lab/
├── manifests/
│   ├── cnpg-cluster.yaml              # Cluster CR: 3 인스턴스, PVC, anti-affinity,
│   │                                  #   리소스, 파라미터, PodMonitor, barman 백업
│   └── barman-cloud-objectstore.yaml  # (선택) CNPG 1.25+ Barman Cloud Plugin 방식
├── monitoring/
│   ├── postgres-alerts.yaml           # PrometheusRule — 알람 10종 + 런북
│   └── grafana-dba-dashboard.json     # Grafana 대시보드 (uid: minidata-cnpg-dba)
├── lab/
│   └── kind-3node.yaml                # required anti-affinity 를 만족하는 3워커 kind
├── scripts/
│   └── validate.py                    # 구조·메트릭 계약·교차 검증 (CI 용)
├── .github/workflows/validate.yml     # push/PR 마다 계약 검증
├── README.md
├── LICENSE
└── .gitignore
```

핵심 산출물이 4개뿐인 것은 의도입니다. 알람과 대시보드가 같은 메트릭 이름을 쓰는지
기계가 검사할 수 있을 만큼 작아야, 6개월 뒤에도 썩지 않습니다(9장).

---

## 2. 아키텍처

### 2-0. 한 장 토폴로지 — 데이터 경로와 관측 경로

```mermaid
flowchart LR
    subgraph K8S["Kubernetes · namespace: database"]
        APP["app / batch"] --> RW["Service<br/>pg-orders-rw"]
        RW --> P1["pg-orders-1<br/>primary<br/>PVC 50Gi + WAL 10Gi"]
        P1 -- "streaming WAL (async)" --> P2["pg-orders-2<br/>standby"]
        P1 -- "streaming WAL (async)" --> P3["pg-orders-3<br/>standby"]
        P2 -. "승격 후보 (switchover / failover)" .-> RW
        OP["CloudNativePG operator"] -. "reconcile<br/>인스턴스 수·역할·백업" .-> P1
    end

    subgraph OBS["namespace: monitoring"]
        EXP["CNPG 내장 exporter<br/>:9187 (파드마다)"]
        KUB["kubelet<br/>volume stats"]
        RULE["PrometheusRule<br/>알람 10종 + 런북"]
        PROM["Prometheus"]
        AM["Alertmanager"]
        GRAF["Grafana<br/>DBA 대시보드 27 패널"]
        ONCALL["Slack / PagerDuty"]
    end

    P1 -. "PodMonitor" .-> EXP
    P2 -. "PodMonitor" .-> EXP
    P3 -. "PodMonitor" .-> EXP
    EXP --> PROM
    KUB --> PROM
    RULE --> PROM
    PROM --> AM --> ONCALL
    PROM --> GRAF
    P2 -- "barman base backup + WAL" --> S3[("S3 · 30일 보관<br/>PITR")]
```

- **데이터 경로**: 앱은 `-rw` 서비스 하나만 본다. primary가 죽으면 오퍼레이터가
  스탠바이를 승격하고 엔드포인트를 바꾼다. 백업은 primary가 아니라 **standby에서** 뜬다.
- **관측 경로**: 지표는 exporter 한 곳(파드 내장 :9187 + kubelet volume stats)에서만
  들어오고, 알람 규칙은 PrometheusRule 한 곳에만 있다. 같은 규칙이 Alertmanager로
  라우팅되고 Grafana 화면과 같은 메트릭 이름을 쓴다(6장의 계약).
- 아래 2-1·2-2는 같은 그림을 데이터/관측으로 나눠 자세히 설명한 것입니다.

### 2-1. 데이터 경로 — 쓰기는 한 곳, 복제는 두 곳

```
                    Kubernetes · namespace: database
 ┌───────────────────────────────────────────────────────────────────────┐
 │                                                                       │
 │  app / batch ──▶ Service pg-orders-rw ──▶ ┌─────────────────────┐     │
 │                                           │ pg-orders-1         │     │
 │                                           │ primary             │     │
 │                                           │ PVC 50Gi + WAL 10Gi │     │
 │                                           └──────────┬──────────┘     │
 │                                streaming WAL (async)  │                │
 │                        ┌─────────────────────────────┴─────────┐      │
 │                        ▼                                       ▼      │
 │            ┌─────────────────────┐                 ┌─────────────────────┐
 │            │ pg-orders-2         │                 │ pg-orders-3         │
 │            │ standby             │                 │ standby             │
 │            └─────────────────────┘                 └─────────────────────┘
 │                                                                       │
 │  CNPG operator ──reconcile──▶ Cluster CR (인스턴스 수·역할·백업을 계속 맞춤) │
 └───────────────────────────────────────────────────────────────────────┘
                              WAL + base backup │
                                                ▼
                 s3://minidata-pg-backups/pg-orders   (retention 30d, PITR)
```

- 애플리케이션은 **`-rw` 서비스 하나만** 봅니다. primary가 죽으면 오퍼레이터가
  스탠바이를 승격하고 서비스 엔드포인트를 새 primary로 바꿉니다(앱은 재연결만).
- base backup은 **standby에서** 뜹니다(`backup.target: prefer-standby`).
  백업이 primary의 I/O와 버퍼 캐시를 밀어내지 않게 하려는 선택입니다.
- 백업은 "있다"가 아니라 "복구된다"가 기준입니다. 그래서 WAL 아카이빙 실패를
  critical 알람(#8)으로 두었습니다 — 아카이빙이 끊기면 PITR 범위가 끊깁니다.

### 2-2. 관측 경로 — 지표는 exporter 한 곳, 알람은 규칙 한 곳

```
 각 파드 :9187 (CNPG 내장 exporter)  ── PodMonitor ────┐
 kubelet (volume stats)              ── ServiceMonitor ─┤
                                                        ▼
                                                   Prometheus ──▶ Alertmanager ──▶ Slack / PagerDuty
                                                        │
                          PrometheusRule (알람 10종) ────┘
                                                        │
                                                        └──▶ Grafana (대시보드 27 패널)
```

- 파드마다 exporter가 붙어 있어 **노드가 죽어도 나머지 2대의 지표는 계속** 들어옵니다.
- CNPG 내장 exporter만 쓰고 별도 postgres_exporter를 두지 않았습니다. 지표 출처가
  하나여야 "이 숫자가 어디서 왔나"를 물을 때 답이 하나입니다.
- 디스크 사용률만은 PostgreSQL이 아니라 kubelet이 압니다(`kubelet_volume_stats_*`).
  DB 내부 지표만 보면 **볼륨이 차는 것을 놓칩니다** — 이 랩에서 kubelet 지표를
  섞은 유일한 이유입니다.

---

## 3. 무엇을 왜 이렇게 선언했나

| 결정 | 값 | 이유 | 대안과 트레이드오프 |
|---|---|---|---|
| 인스턴스 수 | **3** | 한 대가 죽어도 primary + 승격 후보 1대가 남는다. 2대면 노드 유지보수 중 HA가 사라진다 | 5대면 AZ 손실에도 quorum 여유. 비용 1.6배 |
| anti-affinity | **required** / hostname | "HA인 줄 알았는데 한 노드에 3개"를 막는다. 노드가 부족하면 Pending이 뜨는 편이 낫다 | preferred면 유연하지만 HA를 보장하지 않는다 |
| 업데이트 방식 | `switchover` + `unsupervised` | 설정 변경 시 새 파드가 따라잡은 뒤 역할을 넘긴다 → 쓰기 중단이 초 단위. 오퍼레이터가 자동 수행 | `restart`는 더 빠르지만 매번 failover와 같은 유실 위험 |
| 스토리지 | 50Gi + **WAL 10Gi 분리** | 대량 배치로 WAL이 몰릴 때 데이터 볼륨 IOPS를 잡아먹지 않게 | 볼륨 2배 비용, WAL 볼륨도 80% 알람 대상 |
| 복제 | **async** (기본) | 커밋 지연을 늘리지 않는다. RPO는 lag(≤5s) + 아카이빙 주기 | sync(`minSyncReplicas: 1`)면 RPO 0, 대신 커밋이 스탠바이를 기다린다 |
| 백업 | barman-cloud → S3, 30d, **standby에서** | primary I/O 보호 + PITR. 30일은 "잘못된 배치를 발견하는 데 걸리는 시간"에서 나온 값 | 짧으면 S3 비용↓·복구 범위↓, 길면 비용↑ |
| 노출 | PodMonitor만, `enableSuperuserAccess`는 랩에서만 | 운영에서는 TLS + 최소권한 앱 롤 + PgBouncer가 기본(10장) | — |

`enableSuperuserAccess`를 켠 것은 랩에서 `pg_wal_replay_pause` 같은 **장애 재현**을 하기
위해서입니다. 운영 클러스터에서는 끄고 인증서 기반 접속만 허용하는 것을 전제로
매니페스트에 주석을 달아 두었습니다.

### 3-1. 왜 PostgreSQL 16인가

이 랩의 다른 실습(70만 건 편향 데이터, 스트리밍 복제·failover 리허설)이 모두
PostgreSQL 16에서 검증됐기 때문에 버전을 맞췄습니다. 17로 올릴 때는
`imageName` 한 줄만 바꾸면 되고, 업그레이드는 switchover로 진행됩니다.

---

## 4. 리소스·파라미터 사이징

랩은 **2GiB / 2 vCPU 상한**에서 3파드가 노트북 kind에 들어가는 크기로 잡았습니다.
숫자는 감이 아니라 아래 예산에서 나왔습니다.

| 항목 | 랩 값 | 근거 |
|---|---|---|
| `shared_buffers` | 512MiB | 메모리의 25% (PG 기본 관행) |
| `effective_cache_size` | 1536MiB | 메모리의 75% — 플래너에게 "OS 캐시까지 포함해 이만큼 있다"고 알려주는 값(할당 아님) |
| `max_connections` | 150 | (2GiB − 512MiB − 0.75GiB 여유) ÷ 백엔드 평균 5MiB ≈ 153 → 150 |
| `work_mem` | 4MiB | (메모리 × 25%) ÷ max_connections ≈ 3.4MiB → 4MiB. 정렬이 겹치면 커지므로 상한이 아니라 "노드당 상한" |
| `maintenance_work_mem` | 128MiB | autovacuum·인덱스 생성이 동시에 쓰는 양 |
| requests / limits | 500m·1Gi / 2·2Gi | 랩은 노드 자원을 아끼려 requests를 낮게. **운영은 requests=limits(Guaranteed)** |

메모리 예산(2GiB): `shared_buffers 512` + `백엔드 150×5MiB ≈ 750` +
`maintenance 128` + `OS·모니터링 ≈ 600` ≈ **1.94GiB**(2GiB의 95%). 딱 맞습니다.
그래서 `max_connections`를 더 올리려면 `shared_buffers`를 줄이거나 PgBouncer로
동시 세션을 줄여야 합니다 — 커넥션 포화 알람(#3)의 런북이 그 이야기를 합니다.

운영 예시(8GiB / 4 vCPU): `shared_buffers 2GiB`, `max_connections 300`,
`work_mem 16MiB`, `effective_cache_size 6GiB`, requests=limits.

---

## 5. 알람 10종과 임계값 설계 근거

알람은 **"증상"이 아니라 DBA가 조치할 수 있는 지점**에 겁니다. 모든 알람에는
`for`(지속시간)가 있고, 절대값 하나로 끝내지 않습니다.

| # | 알람 | 임계값 | `for` | severity | 왜 이 값인가 |
|---|---|---|---|---|---|
| 1 | 복제 지연 | `lag > 5s` | 2m | warning | async 복제에서 lag이 곧 **RPO**. 5초면 "장애 시 최대 5초 유실"을 받아들인다는 뜻 — SLO·백업 주기와 맞춰 조정. 2분은 체크포인트 폭주로 튀는 값을 걸러낸다 |
| 2 | 장기 트랜잭션 | `max_tx > 60s` | 2m | warning | 60초 넘는 트랜잭션은 autovacuum을 막아(xmin 고정) 블로트·xid 소진을 앞당기고 DDL을 대기시킨다. OLTP에서 60초는 정상 업무가 아니다. 10분 지속이면 critical 승격 |
| 3 | 커넥션 포화 | `used/max > 85%` | 5m | warning | 남은 15%는 슈퍼유저 예약(기본 3) + 모니터링 + 운영자 psql + 풀러 관리 접속 몫. 100%에 닿으면 신규 접속 거부로 *장애처럼* 보이지만 85%면 아직 줄일 시간이 있다 |
| 4 | 데드락 | `increase > 0` (10m) | 0m | warning | 데드락은 세션을 죽여서 없애는 것이 아니라 **락 획득 순서를 고쳐서** 없앤다. 이미 발생한 사실이므로 지연할 이유가 없다 |
| 5 | **XID 래프어라운드** | `age/2^31 > 70%` | 5m | **critical** | 2^31의 70% ≈ 15.0억. 1,000 tx/s면 남은 30%(6.4억)를 7.5일, 10,000 tx/s면 **18시간**에 소진한다. 그래서 "남은 시간"이 아니라 비율로 건다. 넘기면 쓰기가 멈춘다 |
| 6 | 캐시 히트율 급락 | `< 90%` **AND** `1시간 대비 5%p↓` | 10m | warning | 90%만 보면 한산한 새벽에 비율이 흔들려도 울린다. 절대값 + 추세를 함께 요구해 오탐을 줄였다. OLTP 정상은 99%대 |
| 7 | PVC 사용률 | `> 80%` | 10m | warning | 100%에서 쓰기가 멈춘다. 게다가 VACUUM FULL은 테이블 크기만큼, 인덱스 재생성은 인덱스 크기만큼 여유를 더 요구한다. 80%에서 시작해 90%면 확장을 먼저 끝낸다 |
| 8 | WAL 아카이빙 실패 | `increase > 0` (15m) | 5m | **critical** | 아카이빙 실패 = **PITR 범위가 끊겼다**. 게다가 pg_wal이 쌓여 디스크 고갈 → 쓰기 정지로 이어진다. 백업은 "있다"가 아니라 "복구된다"로 판단한다 |
| 9 | 인스턴스 부족 | `desired − up > 0` | 5m | **critical** | 파드가 사라진 경우와, 파드는 있는데 exporter가 DB에 못 붙는 경우를 함께 잡는다. 5분은 rolling switchover의 짧은 공백을 거르는 시간 |
| 10 | 스트리밍 스탠바이 부족 | `< instances − 1` | 5m | warning | 파드는 살아 있는데 복제가 끊긴 상태(네트워크·슬롯·복구 실패)를 잡는다. 이 상태에서 failover하면 **뒤처진 스탠바이로 승격**되어 데이터가 유실된다. `instances-1`로 비교해 클러스터 크기를 바꿔도 규칙이 따라간다 |

### 5-1. "임계값을 어떻게 정했나"를 묻는다면

1. **SLO에서 역산한다.** lag 5초는 RPO 목표에서, PVC 80%는 "확장에 걸리는 시간 ×
   증가 속도"에서 나온다.
2. **여유를 남기는 지점을 계산한다.** 커넥션 85%는 "장애 대응에 필요한 접속 몫"이고,
   XID 70%는 "남은 30%를 소진하는 데 걸리는 시간"이다.
3. **오탐을 먼저 줄인다.** `for`, 두 조건(절대값+추세), `clamp_min`으로 0 나눗셈
   방지. 알람이 하루에 몇 번 울리는지 세어 보고 임계값을 조정한다.
4. **알람이 울리면 할 일이 없으면 그 알람은 지운다.** 런북 없는 알람은 소음이다.

### 5-2. PromQL에서 신경 쓴 것

- **커넥션 포화는 pod 단위로 계산합니다.** 클러스터 합계로 나누면 스탠바이 연결이
  섞여 비율이 희석됩니다.
  ```
  sum by (pod) (cnpg_backends_total) / max by (pod) (cnpg_pg_settings_setting{name="max_connections"})
  ```
- **캐시 히트율은 두 조건**입니다(절대값 미만 AND 1시간 전 대비 하락폭 초과).
  `offset 5m`으로 "5분 전에 끝난 1시간"과 현재 5분을 비교합니다.
- **트래픽이 0이 될 수 있는 비율(캐시 히트율)에는 `clamp_min(…, 1)`**을 넣어 0 나눗셈과
  NaN/Inf를 막았습니다.
- 규칙 `expr`에는 Grafana 변수(`$cluster`)를 쓰지 않습니다. 규칙은 전체 클러스터에
  적용되고, 대상은 라벨(`cluster`, `namespace`)로 좁힙니다.

---

### 5-3. 알람 → 런북 매트릭스

알람이 울린 뒤 **무엇을 먼저 보고, 무엇을 하고, 언제 끝났다고 보는지**를 한 표로
모았습니다. 각 행의 전문(진단 SQL 전체·원인 후보·주의)은
`monitoring/postgres-alerts.yaml`의 해당 규칙 위 주석에 있습니다.
`runbook_url`은 사내 런북 자리표시자입니다(공개 저장소에 사내 주소를 넣지 않음).

| # | 알람 | 신호 (PromQL 요약) | 첫 진단 | 조치 | 끝났다고 보는 기준 |
|---|---|---|---|---|---|
| 1 | `CNPGReplicationLagHigh` | `cnpg_pg_replication_lag > 5` · 2m · warning | primary `pg_stat_replication`(replay_lsn 차이), standby `pg_stat_wal_receiver` | WAL 급증 / 디스크 IOPS / 네트워크 구분 → 필요 시 standby 재구축(`kubectl cnpg destroy` 후 join) | `replay_lag`가 5초 미만으로 10분 유지 + 백업 최근 성공 시각으로 실제 RPO 확인 |
| 2 | `CNPGLongRunningTransaction` | `cnpg_backends_max_tx_duration_seconds > 60` · 2m · warning | `pg_stat_activity`의 `now()-xact_start` 상위, `pg_blocking_pids(pid)`, `pg_locks` | 앱 타임아웃·커넥션 반납 확인 → 필요 시 `pg_terminate_backend` (먼저 `idle_in_transaction_session_timeout`) | 최장 트랜잭션 60초 미만 + `backend_xmin`을 잡는 세션 없음 |
| 3 | `CNPGConnectionSaturationHigh` | 백엔드 수 ÷ `max_connections` × 100 > 85 (pod 단위) · 5m · warning | `pg_stat_activity`를 `usename, state`로 집계 → idle in transaction·누수 확인 | 앱 풀 크기 × 파드 수 재계산, 급하면 PgBouncer(transaction pooling), `max_connections` 인상은 메모리 재계산 후 | 사용률 85% 미만 10분 유지 + 신규 접속 성공 |
| 4 | `CNPGDeadlockDetected` | `increase(cnpg_pg_stat_database_deadlocks[10m]) > 0` · 0m · warning | `kubectl logs … \| grep -A20 "deadlock detected"`, `pg_stat_database.deadlocks` | 서로 반대 순서로 잡는 코드 경로 찾기 → 락 순서 통일(PK 오름차순)·트랜잭션 단축·재시도(백오프) | 10분 창 0건 + 재현 경로가 수정됨(세션 kill은 조치가 아님) |
| 5 | `CNPGTransactionIDWraparoundRisk` | `age(datfrozenxid) / 2^31 × 100 > 70` · 5m · **critical** | `pg_database`의 `age(datfrozenxid)`, `backend_xmin` 상위, 비활성 복제 슬롯, `pg_prepared_xacts` | xmin을 잡는 트랜잭션·슬롯·2PC 제거 → 대상 테이블 `VACUUM (FREEZE)` → 90% 이상이면 다운타임 계획 | 사용률 70% 아래로 내려가고 유지 (2^31의 70% ≈ 15.0억) |
| 6 | `CNPGCacheHitRatioDrop` | 히트율 < 90% **AND** 1시간 전 대비 5%p↓ · 10m · warning | `pg_statio_user_tables` 미스 상위, `pg_stat_statements`의 `shared_blks_read` 상위 | 플랜·인덱스·쿼리 수정이 먼저, `shared_buffers` 증설은 재기동이 필요해 마지막 | OLTP 정상대(99%대)로 회복 + 같은 쿼리가 다시 안 튀는지 확인 |
| 7 | `CNPGPersistentVolumeFillingUp` | `kubelet_volume_stats_used/capacity × 100 > 80` · 10m · warning | `kubectl get pvc`, `pg_total_relation_size` 상위 객체, `pg_ls_waldir()`, 비활성 슬롯 | StorageClass가 `allowVolumeExpansion`이면 `kubectl patch`로 증설, 아니면 이전. 삭제·아카이브는 마지막 수단 | 사용률 80% 미만 + 증가율이 다시 완만 |
| 8 | `CNPGWALArchiveFailing` | `increase(cnpg_pg_stat_archiver_failed_count[15m]) > 0` · 5m · **critical** | `kubectl cnpg status`, `pg_stat_archiver`(`last_failed_wal`, `last_failed_time`), barman 로그의 S3 오류 | IAM 키·버킷 정책·endpoint 수정 → 수동 백업 1회(`kubectl cnpg backup`) | `last_archived_time` 갱신 + 밀린 WAL이 대역폭을 먹지 않고 소진 |
| 9 | `CNPGInstanceDown` | `cnpg_collector_instances − count(cnpg_collector_up == 1) > 0` · 5m · **critical** | `kubectl get pods -o wide -L cnpg.io/instanceRole`, `describe`(스케줄링·OOM·PVC attach), `kubectl cnpg status` | 단순 재시작이면 오퍼레이터가 재구축. 2대 이상 동시면 노드/스토리지 장애부터 의심 | `cnpg_collector_up` 수 = 인스턴스 수, primary + 승격 후보 유지 |
| 10 | `CNPGStreamingReplicasDegraded` | `cnpg_pg_replication_streaming_replicas < cnpg_collector_instances − 1` · 5m · warning | primary `pg_stat_replication`(`state`, `sync_state`, `write/flush/replay_lag`), `pg_replication_slots` | standby 로그 → 슬롯/WAL 확인 → 필요 시 재구축(재구축 중에도 primary는 쓰기 가능) | 스트리밍 스탠바이 수 = 인스턴스 수 − 1 (`state = streaming`) |

읽는 순서: **1·10(가용성 여유) → 9(인스턴스) → 8(복구 가능성) → 5(쓰기 정지 위험)**
순으로 심각도가 올라갑니다. 3·7은 "지금은 되지만 곧 멈춘다", 2·4·6은 "지금 느리거나
일부 요청이 실패한다"입니다.

## 6. 메트릭 계약 — 알람과 대시보드가 같은 숫자를 보게

알람은 A라는 이름을, 대시보드는 B라는 이름을 쓰면 **화면은 멀쩡한데 알람은 영원히
울리지 않습니다.** 그래서 이 랩은 메트릭 목록을 계약으로 고정하고, 검증기가
"계약에 없는 메트릭"과 "알람에만 있고 화면에 없는 메트릭"을 실패로 처리합니다.

| 메트릭 | 출처 | 쓰는 곳 |
|---|---|---|
| `cnpg_collector_up`, `cnpg_collector_instances` | exporter | 알람 #9, 개요 |
| `cnpg_pg_replication_lag` | exporter (스탠바이) | 알람 #1, 개요 |
| `cnpg_pg_replication_streaming_replicas` | exporter (primary) | 알람 #10, 개요 |
| `cnpg_pg_replication_in_recovery` | exporter | 개요(현재 primary 표시) |
| `cnpg_backends_total{state,datname}` | exporter | 알람 #3, 대시보드(state별) |
| `cnpg_pg_settings_setting{name}` | exporter | 알람 #3 (max_connections) |
| `cnpg_backends_max_tx_duration_seconds` | exporter | 알람 #2 |
| `cnpg_backends_waiting_total` | exporter | 대시보드(대기 백엔드) |
| `cnpg_pg_stat_database_blks_hit` / `blks_read` | exporter | 알람 #6, 개요 |
| `cnpg_pg_stat_database_deadlocks` | exporter | 알람 #4 |
| `cnpg_pg_stat_database_xact_commit` / `xact_rollback` | exporter | 대시보드(TPS) |
| `cnpg_pg_database_xid_age` | exporter | 알람 #5, 개요 |
| `cnpg_pg_database_size_bytes` | exporter | 대시보드(크기·database 변수) |
| `cnpg_pg_stat_archiver_archived_count` / `failed_count` | exporter | 알람 #8, 대시보드 |
| `kubelet_volume_stats_used_bytes` / `capacity_bytes` | kubelet | 알람 #7, 대시보드 |

**버전에 따라 이름이 다를 수 있는 메트릭**은 `cnpg_pg_database_xid_age`와
`cnpg_pg_stat_archiver_*`입니다. CNPG 마이너 릴리스에서 지표 이름이 바뀐 전례가
있으므로, 아래 명령으로 **한 번 대조**하고 다르면 `postgres-alerts.yaml`의 expr
한 줄만 고칩니다(검증기가 계약 위반으로 알려 줍니다).

```bash
kubectl -n database port-forward pod/pg-orders-1 9187:9187 &
curl -s localhost:9187/metrics | grep -E '^cnpg_(pg_replication_lag|pg_database_xid_age|pg_stat_archiver_failed_count)'
```

---

## 7. 로컬에서 띄우기 (kind / minikube)

필요한 것: Docker, `kubectl`, `kind`(또는 minikube), `helm`, 선택 `kubectl-cnpg` 플러그인
(`kubectl krew install cnpg`).

### 7-1. 3워커 클러스터

```bash
kind create cluster --config lab/kind-3node.yaml
kubectl get nodes          # control-plane 1 + worker 3
```

워커가 3개인 이유는 `required` anti-affinity 때문입니다. 워커가 2개면 세 번째
파드가 Pending에 남습니다(그게 정상 동작입니다 — HA를 포기하지 않는 선택).

### 7-2. 스토리지

kind에는 기본 StorageClass가 없습니다. 로컬 프로비저너를 깔고 기본으로 지정합니다.

```bash
kubectl apply -f https://raw.githubusercontent.com/rancher/local-path-provisioner/v0.0.30/deploy/local-path-storage.yaml
kubectl patch storageclass local-path \
  -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}'
kubectl get storageclass
```

minikube는 `standard`가 기본으로 있으므로 스토리지 단계를 건너뜁니다
(`minikube start --nodes 4 --driver docker` — 워커 3대가 필요하고, 워커마다
2.5Gi 이상 메모리를 잡아야 파드 3개가 뜹니다).
매니페스트는 `storageClass`를 비워 두었기 때문에 **클러스터 기본값을 그대로** 씁니다.

### 7-3. CloudNativePG 오퍼레이터

```bash
helm repo add cnpg https://cloudnative-pg.github.io/charts && helm repo update
helm upgrade --install cnpg cnpg/cloudnative-pg -n cnpg-system --create-namespace
kubectl -n cnpg-system rollout status deploy/cnpg-cloudnative-pg
```

### 7-4. 네임스페이스와 시크릿

```bash
kubectl create namespace database

kubectl -n database create secret generic pg-orders-app \
  --from-literal=username=orders_app \
  --from-literal=password="$(openssl rand -base64 24)"

kubectl -n database create secret generic pg-orders-superuser \
  --from-literal=username=postgres \
  --from-literal=password="$(openssl rand -base64 24)"

# S3 없이 랩만 돌릴 때는 매니페스트의 spec.backup 블록을 주석 처리하고 이 단계를 건너뛴다
kubectl -n database create secret generic pg-orders-backup-s3 \
  --from-literal=ACCESS_KEY_ID=... \
  --from-literal=ACCESS_KEY_SECRET=... \
  --from-literal=REGION=ap-northeast-2
```

시크릿을 매니페스트에 넣지 않은 것은 의도입니다. 운영에서는 Sealed Secrets 또는
External Secrets + 키 로테이션으로 관리합니다(10장).

### 7-5. 클러스터 기동과 확인

```bash
kubectl apply -f manifests/cnpg-cluster.yaml
kubectl -n database get cluster pg-orders -w          # Ready 가 될 때까지
kubectl -n database get pods -o wide -L cnpg.io/instanceRole
kubectl cnpg status pg-orders

# 복제 확인
kubectl cnpg psql pg-orders -- -c \
  "select client_addr, state, sync_state, replay_lag from pg_stat_replication;"
kubectl cnpg psql pg-orders -- -c "show max_connections;"      # 150
```

파드가 **서로 다른 노드**에 있는지 `-o wide`의 NODE 열로 확인하세요.
같은 노드에 두 개가 있으면 anti-affinity가 적용되지 않은 것입니다.

### 7-6. 모니터링 스택

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm upgrade --install kps prometheus-community/kube-prometheus-stack \
  -n monitoring --create-namespace \
  --set prometheus.prometheusSpec.podMonitorSelectorNilUsesHelmValues=false \
  --set prometheus.prometheusSpec.ruleSelectorNilUsesHelmValues=false \
  --set prometheus.prometheusSpec.serviceMonitorSelectorNilUsesHelmValues=false

kubectl apply -f monitoring/postgres-alerts.yaml
```

세 개의 `…SelectorNilUsesHelmValues=false`가 핵심입니다. 기본값으로 설치하면
`release: kube-prometheus-stack` 라벨이 붙은 것만 수집하기 때문에, CNPG가 만든
PodMonitor와 이 PrometheusRule을 **조용히 무시**합니다(알람이 안 오는 흔한 이유).

Prometheus UI에서 `cnpg_collector_up`을 조회해 인스턴스 3개가 보이는지 확인하고,
Status → Rules에서 `cnpg.ha` 그룹의 알람 10종을 확인합니다.

### 7-7. 대시보드 임포트

```bash
kubectl -n monitoring port-forward svc/kps-grafana 3000:80
kubectl -n monitoring get secret kps-grafana -o jsonpath='{.data.admin-password}' | base64 -d; echo
```

Grafana(admin) → Dashboards → New → **Import** → `monitoring/grafana-dba-dashboard.json`
업로드 → 데이터소스로 Prometheus 선택. `uid`가 고정돼 있어 다시 임포트해도 중복이
생기지 않고 갱신됩니다. 프로비저닝으로 관리하려면 ConfigMap에
`grafana_dashboard: "1"` 라벨을 붙여 JSON을 넣으면 됩니다.

---

## 8. 알람을 실제로 울려 보기

알람은 "만들었다"보다 "울리는 것을 봤다"가 증명입니다. 난이도 순으로 정리했습니다.

| # | 대상 알람 | 재현 | 확인 포인트 |
|---|---|---|---|
| 2 | 장기 트랜잭션 | `kubectl cnpg psql pg-orders -- -c "begin; select pg_sleep(90); commit;"` | 60초를 넘긴 뒤 2분이 지나면 warning. 대시보드 "최장 트랜잭션"이 계단처럼 올라간다 |
| 3 | 커넥션 포화 | `kubectl -n database exec -it pg-orders-1 -c postgres -- pgbench -i -s 5 orders` 후 `pgbench -c 130 -T 120 orders` | 130/150 = 87% → 5분 뒤 알람. `pg_stat_activity` state 분포와 함께 본다 |
| 1 | 복제 지연 | standby 파드에서 `select pg_wal_replay_pause();` → primary에서 `pgbench -c 8 -T 60 orders` | lag이 쌓이고 2분 뒤 알람. `pg_wal_replay_resume();`으로 해소 |
| 4 | 데드락 | 두 세션에서 서로 반대 순서로 UPDATE (`begin; update lab_deadlock set v=v+1 where id=1; update … where id=2;`) | `deadlock detected` 로그 + 알람 1건. 한쪽이 자동 롤백된다 |
| 8 | WAL 아카이빙 실패 | `kubectl -n database patch secret pg-orders-backup-s3 -p '{"data":{"ACCESS_KEY_SECRET":"'$(echo -n wrong | base64)'"}}'` | 15분 안에 실패 카운터 증가 → critical. 복구 후 수동 백업 1회 |
| 9 | 인스턴스 부족 | `kubectl -n database patch cluster pg-orders --type merge -p '{"spec":{"instances":4}}'` | desired 4 / up 3 → 5분 뒤 알람. 되돌리면 해소(오퍼레이터가 파드를 정리) |
| 7 | PVC 사용률 | 임계값을 잠시 낮추거나 `kubectl patch pvc pg-orders-1 -p '{"spec":{"resources":{"requests":{"storage":"60Gi"}}}}'`로 확장 경로를 먼저 검증 | 랩에서 41Gi를 채우는 것은 비권장. 알람 경로는 임계값 조정으로 확인 |
| 10 | 스탠바이 부족 | 스탠바이의 wal receiver를 끊고(NetworkPolicy로 5432 차단) 5분 유지 | `pg_stat_replication`에서 행이 사라진다. 일시적 재시작으로는 5분을 못 채운다 |
| 5 | XID 70% | **즉시 재현 불가** — 임계값을 0.01%로 낮춘 사본으로 알람 경로만 확인하고 원복 | 실제 값은 `select age(datfrozenxid) from pg_database;`로 본다 |
| 6 | 캐시 히트율 급락 | 인위적으로 떨어뜨리기 어렵다. `shared_buffers` 축소 + 대량 스캔으로 시도 | 두 조건(절대값+추세) 중 하나만 만족하면 울리지 않는 것을 확인 |

데드락 드릴용 테이블은 먼저 만들어 둡니다.

```bash
kubectl cnpg psql pg-orders -- -c "
  create table if not exists lab_deadlock(id int primary key, v int);
  insert into lab_deadlock values (1,0),(2,0) on conflict do nothing;"
```

`kubectl cnpg psql`은 플러그인이 없으면 다음으로 대체합니다.

```bash
kubectl -n database exec -it pg-orders-1 -c postgres -- psql -U postgres -d orders
```

---

## 9. 검증 — 이 저장소에서 확인한 것과 클러스터에서 확인할 것

```bash
python3 scripts/validate.py
```

CI에서는 `.github/workflows/validate.yml`이 push/PR마다 같은 검사를 돌립니다.

```
· denylist 검사 건너뜀 (MINIDATA_DENY 미설정)
· Cluster  : instances=3, anti-affinity=required, backup=prefer-standby
· Alerts   : 10종 (critical=3)
· Dashboard: panels=27

✓ 검증 통과
```

검증기가 보는 것:

- **클러스터 선언** — 인스턴스 3, required anti-affinity, WAL 분리, requests/limits,
  initdb secret 참조, `enablePodMonitor`, barman `s3://` 경로·자격증명 참조,
  평문 password 부재
- **알람 규칙** — 10종인지, 이름 중복, `for` 형식, severity, summary/description/
  runbook/runbook_url 존재, 규칙 expr에 Grafana 변수 금지, 괄호·인용 균형,
  알 수 없는 함수, **계약에 없는 메트릭**
- **대시보드** — JSON 파싱, `id: null`·고정 `uid`, 템플릿 변수 3종, 패널 id 중복,
  24칸 격자 초과, 모든 target의 datasource, unit, thresholds 기저값
- **교차** — 알람이 쓰는 메트릭이 대시보드에도 있는지(화면과 알람이 따로 놀지 않게),
  계약에만 있고 아무도 안 쓰는 메트릭이 없는지
- **(선택) 금지 문자열** — `MINIDATA_DENY=/path/to/list` 로 본명·회사명·계정 목록을
  **저장소 밖에서** 받아 전체 파일을 검사합니다. 목록 자체를 커밋하지 않기 위한 구조입니다

| 검증 항목 | 이 저장소에서 | 클러스터에서 |
|---|---|---|
| YAML 파싱·구조 | `scripts/validate.py` | — |
| JSON 문법·구조 | `json.tool` + `validate.py` | Grafana Import |
| PromQL 문법 | 괄호·함수·메트릭 계약까지만 | `promtool check rules monitoring/postgres-alerts.yaml` |
| 알람 발화 | — | 8장 드릴 |
| CNPG 기동·복제·failover | — | 7장 절차 |
| 대시보드 렌더링 | 패널 구조 | Grafana에서 데이터 확인 |

이 저장소를 만든 환경에는 컨테이너 런타임이 없어 **클러스터를 실제로 기동하지는
못했습니다.** 그래서 7–8장을 "명령 단위"로 적어 두었고, 검증 범위를 위 표처럼
나눠 두었습니다. 없는 측정값을 지어내지 않는 것이 알람 설계보다 먼저입니다.

---

## 10. 운영으로 옮길 때 (hardening 체크리스트)

- [ ] **TLS** — CNPG 자동 인증서 사용, `pg_hba`는 `hostssl`만, 앱은 `sslmode=verify-full`
- [ ] **superuser 차단** — `enableSuperuserAccess: false`, 앱 롤은 최소권한 +
      `CONNECTION LIMIT`, 운영자 접속은 인증서 기반
- [ ] **PgBouncer** — `Pooler` CRD(transaction pooling)를 앞에 두고 `max_connections`는
      실제 동시 실행 수 기준으로 낮춘다. 커넥션 포화 알람의 근본 해법
- [ ] **Secrets** — Sealed Secrets/External Secrets, S3 키 로테이션, 만료 알람
- [ ] **백업 리허설** — 월 1회 PITR 복구를 실제로 수행하고 RTO를 기록
      (백업 성공률이 아니라 **복구 성공**이 지표)
- [ ] **AZ 분산** — `topology.kubernetes.io/zone` anti-affinity + 스토리지 zone 제약 확인
- [ ] **PDB** — 노드 drain 시 2대 이상 동시 축출을 막는 `PodDisruptionBudget`
- [ ] **QoS** — requests=limits(Guaranteed), memory limit ≥ shared_buffers + 백엔드 예산
- [ ] **NetworkPolicy** — 앱 네임스페이스 → 5432 인바운드만, 이그레스는 S3·DNS만
- [ ] **알람 라우팅** — critical은 호출, warning은 업무 채널. `instance down`이 뜨면
      같은 클러스터의 lag 알람을 **억제(inhibition)** 해 중복 호출을 막는다
- [ ] **런북 주소** — `runbook_url`을 실제 사내 런북으로 교체(현재는 자리표시자)

---

## 11. 확장 로드맵

1. **`promtool` 단위 테스트** — 가상 시계열로 10개 알람의 발화/비발화를 CI에서 검증
   (지금은 구조·계약만 검사)
2. **커스텀 쿼리** — `pg_stat_statements` 상위 쿼리, 테이블/인덱스 블로트,
   비활성 복제 슬롯이 잡고 있는 WAL 크기를 지표로 승격 → "슬롯이 WAL을 붙잡고 있음" 알람
3. **PgBouncer 풀 지표** — `pgbouncer_pools_*`로 대기 시간·풀 포화 감시
4. **RPO/RTO 대시보드** — lag·아카이빙 지연·마지막 복구 리허설 결과를 한 화면에
5. **DR** — CNPG `replica` 클러스터(다른 리전)로 승격 가능한 읽기 복제 구성

---

## 12. 이 랩이 대응하는 운영 역량

공고에서 반복되는 문장을 이 저장소의 증거와 맞춰 두었습니다. (회사명은 쓰지 않았습니다 —
특정 회사의 JD를 배끼는 대신, 요건 자체를 증명하는 쪽을 택했습니다.)

| 요건 | 이 저장소의 증거 |
|---|---|
| 쿠버네티스에서 DB 운영(Operator 기반) | Cluster CR 1개로 HA·스토리지·백업·모니터링을 선언하고 오퍼레이터에 위임 |
| 고가용성·failover 설계 | required anti-affinity, switchover 업데이트, 스탠바이 부족 알람, RPO를 숫자로 설명 |
| Prometheus/Alertmanager 모니터링 체계 | 알람 10종 + 런북 + 메트릭 계약 + 알람↔대시보드 교차 검증 |
| Grafana 대시보드 | 27패널 DBA 뷰, 템플릿 변수 3종, 알람과 같은 임계값 |
| 백업·복구(RPO/RTO) | barman→S3 PITR, WAL 아카이빙 실패 critical 알람, 복구 리허설 체크리스트 |
| 운영 자동화/코드화 | 선언형 매니페스트 + `scripts/validate.py`(CI: `.github/workflows/validate.yml`) |
| 장애 대응 절차 | 알람별 *진단 SQL → 조치 → 확인* 을 주석·annotation에 동시에 기록 |

다만 이 랩은 **운영 클러스터가 아니라 재현 가능한 최소 구성**입니다. 규모·비용·조직
결정(멀티리전, 컴플라이언스, 온콜 체계)은 여기에 없고, 10장 체크리스트가 그 경계입니다.

---

## 13. 참고

- CloudNativePG 문서 — <https://cloudnative-pg.io/documentation/>
  (백업/복구, 모니터링, anti-affinity, Barman Cloud Plugin)
- PostgreSQL 문서 — Monitoring Database Activity, Routine Vacuuming,
  Transaction ID Wraparound
- Prometheus — Alerting rules / best practices
- Grafana — Provisioning dashboards

## 라이선스

MIT © 2026 minidata
