#!/usr/bin/env python3
"""validate.py — 모니터링 랩의 "계약"을 코드로 검증한다.

왜 필요한가
  매니페스트가 YAML로 파싱되는 것과, 그 안의 약속이 서로 맞는 것은 다른 문제다.
  이 랩에는 세 가지 계약이 있다.
    1) 클러스터 선언   : 3 인스턴스 / required anti-affinity / 백업 / exporter
    2) 알람 규칙       : 10종, 각각 severity·for·runbook, 그리고 존재하는 메트릭만 사용
    3) 대시보드        : 임포트 가능한 JSON, 패널 격자·id·데이터소스, 같은 메트릭 집합
  알람과 대시보드가 서로 다른 메트릭 이름을 쓰면, 화면은 멀쩡한데 알람은
  영원히 울리지 않는 상태가 된다. 이 스크립트는 그 상태를 CI에서 막는다.

사용
  python3 scripts/validate.py                # 전체 검증
  MINIDATA_DENY=/path/to/deny.txt python3 scripts/validate.py
      → 저장소에 넣으면 안 되는 문자열(본명·회사명·계정 등)을 외부 파일에서 읽어
        모든 텍스트 파일을 검사한다. 목록 자체를 저장소에 남기지 않기 위한 구조다.

종료 코드
  0 = 통과, 1 = 실패(위반 목록 출력)
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
errors: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        errors.append(msg)


# ---------------------------------------------------------------------------
# 메트릭 계약: 알람·대시보드가 참조해도 되는 메트릭과 그 출처
#   cnpg_*    : CloudNativePG 오퍼레이터 내장 exporter (:9187)
#   kubelet_* : kube-prometheus-stack 이 수집하는 kubelet/cAdvisor 지표
# 새 메트릭을 쓰려면 여기에 출처와 함께 추가한다(= 문서화 강제).
# ---------------------------------------------------------------------------
METRIC_CONTRACT = {
    "cnpg_collector_up": "exporter",
    "cnpg_collector_instances": "exporter",
    "cnpg_pg_replication_lag": "exporter",
    "cnpg_pg_replication_in_recovery": "exporter",
    "cnpg_pg_replication_streaming_replicas": "exporter",
    "cnpg_backends_total": "exporter",
    "cnpg_backends_max_tx_duration_seconds": "exporter",
    "cnpg_backends_waiting_total": "exporter",
    "cnpg_pg_settings_setting": "exporter",
    "cnpg_pg_stat_database_blks_hit": "exporter",
    "cnpg_pg_stat_database_blks_read": "exporter",
    "cnpg_pg_stat_database_deadlocks": "exporter",
    "cnpg_pg_stat_database_xact_commit": "exporter",
    "cnpg_pg_stat_database_xact_rollback": "exporter",
    "cnpg_pg_database_xid_age": "exporter",
    "cnpg_pg_database_size_bytes": "exporter",
    "cnpg_pg_stat_archiver_archived_count": "exporter",
    "cnpg_pg_stat_archiver_failed_count": "exporter",
    "kubelet_volume_stats_used_bytes": "kubelet",
    "kubelet_volume_stats_capacity_bytes": "kubelet",
}

PROMQL_FUNCS = {
    "sum", "min", "max", "avg", "count", "group", "stddev", "stdvar", "topk",
    "bottomk", "quantile", "count_values", "rate", "irate", "increase", "delta",
    "idelta", "deriv", "predict_linear", "clamp_min", "clamp_max", "clamp",
    "abs", "ceil", "floor", "round", "absent", "absent_over_time", "histogram_quantile",
    "label_replace", "label_join", "time", "vector", "scalar", "sort", "sort_desc",
    "avg_over_time", "max_over_time", "min_over_time", "sum_over_time",
    "count_over_time", "last_over_time", "changes", "resets", "holt_winters",
}
PROMQL_KEYWORDS = {"by", "without", "on", "ignoring", "group_left", "group_right",
                   "offset", "bool", "and", "or", "unless", "atan2"}
DURATION_RE = re.compile(r"^\d+(ms|s|m|h|d|w|y)$")
METRIC_RE = re.compile(r"\b((?:cnpg|kubelet)_[a-z0-9_]+)\b")
FUNC_RE = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*\(")


def metrics_in(expr: str) -> set[str]:
    return set(METRIC_RE.findall(expr))


def check_expr_syntax(expr: str, where: str) -> None:
    """괄호/중괄호/대괄호 균형과 문자열 인용을 검사한다.
    PromQL 파서가 아니라 '오타로 규칙이 통째로 죽는' 경우를 잡는 최소 검사다.
    실제 문법 검증은 클러스터에서 `promtool check rules` 로 한다(README 참고).
    """
    pairs = {")": "(", "]": "[", "}": "{"}
    stack, in_str = [], False
    for ch in expr:
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack.pop() != pairs[ch]:
                check(False, f"{where}: 괄호 불균형 (불필요한 '{ch}')")
                return
    check(not stack, f"{where}: 닫히지 않은 괄호 {''.join(stack)!r}")
    check(not in_str, f"{where}: 닫히지 않은 문자열 인용")

    for name in FUNC_RE.findall(expr):
        if name in PROMQL_KEYWORDS or name in PROMQL_FUNCS:
            continue
        # 집계 뒤의 by(...) / on(...) 는 위에서 걸러진다.
        check(False, f"{where}: 알 수 없는 함수 {name}()")

    for m in METRIC_RE.findall(expr):
        check(m in METRIC_CONTRACT,
              f"{where}: 계약에 없는 메트릭 {m} (METRIC_CONTRACT에 출처와 함께 추가)")


def load_all_yaml(path: pathlib.Path) -> list:
    with path.open(encoding="utf-8") as f:
        return [d for d in yaml.safe_load_all(f) if d is not None]


# ---------------------------------------------------------------------------
# 1) 클러스터 매니페스트
# ---------------------------------------------------------------------------
def validate_cluster() -> dict:
    path = ROOT / "manifests" / "cnpg-cluster.yaml"
    check(path.exists(), "manifests/cnpg-cluster.yaml 없음")
    docs = load_all_yaml(path)
    check(len(docs) == 1, "cnpg-cluster.yaml 은 문서 1개여야 한다")
    c = docs[0]

    # CRD가 모르는 키를 조용히 버리는 것을 막는다(오타로 설정이 무시되는 사고).
    ALLOWED_SPEC = {
        "instances", "imageName", "imagePullPolicy", "imagePullSecrets",
        "imageCatalogRef", "primaryUpdateMethod", "primaryUpdateStrategy",
        "enableSuperuserAccess", "superuserSecret", "storage", "walStorage",
        "resources", "bootstrap", "postgresql", "monitoring", "affinity",
        "topologySpreadConstraints", "inheritedMetadata", "backup", "plugins",
        "externalClusters", "certificates", "replicationSlots", "serviceAccountTemplate",
        "managed", "failoverDelay", "switchoverDelay", "startDelay", "stopDelay",
        "smartShutdownTimeout", "minSyncReplicas", "maxSyncReplicas", "replica",
        "env", "envFrom", "nodeMaintenanceWindow", "tablespaces",
        "projectedVolumeTemplate", "ephemeralVolume", "logLevel",
    }
    spec_keys = set(c.get("spec", {}))
    check(not (spec_keys - ALLOWED_SPEC),
          f"Cluster spec 에 알 수 없는 키: {sorted(spec_keys - ALLOWED_SPEC)}")

    check(c.get("apiVersion") == "postgresql.cnpg.io/v1", "Cluster apiVersion 오류")
    check(c.get("kind") == "Cluster", "kind 는 Cluster 여야 한다")
    name = c.get("metadata", {}).get("name")
    check(name == "pg-orders", f"클러스터 이름이 pg-orders 가 아니다: {name}")
    check(bool(c.get("metadata", {}).get("namespace")), "namespace 누락")

    spec = c.get("spec", {})
    check(spec.get("instances") == 3, "instances 는 3(primary 1 + standby 2)이어야 한다")
    check(bool(spec.get("imageName")), "imageName 누락(태그 없는 latest 금지)")

    storage = spec.get("storage", {})
    check(bool(storage.get("size")), "storage.size 누락")
    check("storageClass" not in storage,
          "storage.storageClass 는 비워 두어 클러스터 기본값을 쓰도록 한다(README 참고)")
    check(bool(spec.get("walStorage", {}).get("size")), "walStorage.size 누락")

    res = spec.get("resources", {})
    for part in ("requests", "limits"):
        for key in ("cpu", "memory"):
            check(key in res.get(part, {}), f"resources.{part}.{key} 누락")

    aff = spec.get("affinity", {})
    check(aff.get("enablePodAntiAffinity") is True, "affinity.enablePodAntiAffinity=true 필요")
    check(aff.get("podAntiAffinityType") == "required", "anti-affinity 는 required 여야 한다")
    check(bool(aff.get("topologyKey")), "affinity.topologyKey 누락")

    init = spec.get("bootstrap", {}).get("initdb", {})
    check(bool(init.get("database")), "bootstrap.initdb.database 누락")
    check(bool(init.get("owner")), "bootstrap.initdb.owner 누락")
    check(bool(init.get("secret", {}).get("name")), "bootstrap.initdb.secret.name 누락")
    check("password" not in json.dumps(c), "매니페스트에 평문 password 로 보이는 키가 있다")

    check(spec.get("monitoring", {}).get("enablePodMonitor") is True,
          "monitoring.enablePodMonitor=true 여야 exporter 지표가 수집된다")

    backup = spec.get("backup", {})
    check(backup.get("target") in ("prefer-standby", "primary"), "backup.target 누락/오류")
    check(bool(backup.get("retentionPolicy")), "backup.retentionPolicy 누락")
    barman = backup.get("barmanObjectStore", {})
    check(str(barman.get("destinationPath", "")).startswith("s3://"),
          "backup.barmanObjectStore.destinationPath 는 s3:// 로 시작해야 한다")
    check(bool(barman.get("s3Credentials", {}).get("accessKeyId", {}).get("name")),
          "s3Credentials.accessKeyId Secret 참조 누락")
    check(bool(barman.get("wal", {}).get("compression")), "WAL 압축 설정 누락")
    return spec


# ---------------------------------------------------------------------------
# 2) PrometheusRule
# ---------------------------------------------------------------------------
EXPECTED_ALERTS = 10


def validate_rules() -> dict:
    path = ROOT / "monitoring" / "postgres-alerts.yaml"
    check(path.exists(), "monitoring/postgres-alerts.yaml 없음")
    docs = load_all_yaml(path)
    check(len(docs) == 1, "postgres-alerts.yaml 은 문서 1개여야 한다")
    rule = docs[0]
    check(rule.get("apiVersion") == "monitoring.coreos.com/v1", "PrometheusRule apiVersion 오류")
    check(rule.get("kind") == "PrometheusRule", "kind 는 PrometheusRule 이어야 한다")
    labels = rule.get("metadata", {}).get("labels", {})
    check("release" in labels, "PrometheusRule 에 release 라벨 필요(kube-prometheus-stack 선택 조건)")

    alerts = []
    for group in rule.get("spec", {}).get("groups", []):
        check(bool(group.get("name")), "group 이름 누락")
        for r in group.get("rules", []):
            if "alert" in r:
                alerts.append((group["name"], r))

    check(len(alerts) == EXPECTED_ALERTS,
          f"알람은 {EXPECTED_ALERTS}종이어야 한다(현재 {len(alerts)})")
    names = [r["alert"] for _, r in alerts]
    check(len(names) == len(set(names)), "알람 이름 중복")

    for gname, r in alerts:
        where = f"rule[{r['alert']}]"
        expr = r.get("expr", "")
        check(bool(expr.strip()), f"{where}: expr 비어 있음")
        check("for" in r, f"{where}: for 누락(지속시간 없이 울리면 노이즈)")
        check(DURATION_RE.match(str(r.get("for", ""))) is not None,
              f"{where}: for 형식 오류 {r.get('for')!r}")
        sev = r.get("labels", {}).get("severity")
        check(sev in ("warning", "critical"), f"{where}: severity 는 warning/critical")
        ann = r.get("annotations", {})
        for key in ("summary", "description", "runbook", "runbook_url"):
            check(bool(ann.get(key)), f"{where}: annotations.{key} 누락")
        check(str(ann.get("runbook_url", "")).startswith("https://"),
              f"{where}: runbook_url 은 https 여야 한다")
        check("$" not in expr, f"{where}: 규칙 expr 에 Grafana 변수($) 사용 금지")
        check_expr_syntax(expr, where)
        # 지속시간이 있는 알람은 for 가 0이 아니어야 의미가 있다
        if r["for"] != "0m":
            check(r["for"] != "0s", f"{where}: for=0s 는 for 를 생략한 것과 같다")
    return {"alerts": alerts, "names": names}


# ---------------------------------------------------------------------------
# 3) Grafana 대시보드
# ---------------------------------------------------------------------------
def validate_dashboard() -> dict:
    path = ROOT / "monitoring" / "grafana-dba-dashboard.json"
    check(path.exists(), "monitoring/grafana-dba-dashboard.json 없음")
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        check(False, f"대시보드 JSON 파싱 실패: {e}")
        return {}

    check(d.get("uid") == "minidata-cnpg-dba", "uid 는 minidata-cnpg-dba 로 고정(재임포트 시 중복 방지)")
    check(d.get("id") is None, "id 는 null 이어야 임포트된다")
    check(isinstance(d.get("schemaVersion"), int), "schemaVersion 이 정수가 아니다")
    check(bool(d.get("title")), "title 누락")

    var_names = [v.get("name") for v in d.get("templating", {}).get("list", [])]
    for need in ("datasource", "cluster", "database"):
        check(need in var_names, f"템플릿 변수 {need} 누락")
    # 데이터소스 변수는 __inputs 없이 임포트되게 해야 한다
    check("__inputs" not in d, "__inputs 를 쓰지 말고 datasource 변수로 대체한다")

    panels = d.get("panels", [])
    check(len(panels) > 10, "패널이 너무 적다")
    ids, exprs = [], []
    for p in panels:
        where = f"panel[{p.get('title')}]"
        check(isinstance(p.get("id"), int), f"{where}: id 누락")
        ids.append(p.get("id"))
        g = p.get("gridPos", {})
        check(g.get("x", 99) + g.get("w", 99) <= 24, f"{where}: 격자 24칸 초과")
        check(g.get("y") is not None, f"{where}: gridPos.y 누락")
        if p["type"] == "row":
            check(bool(p.get("title")), f"{where}: row 제목 누락")
            continue
        check(p.get("datasource", {}).get("uid") == "${datasource}",
              f"{where}: datasource 는 ${{datasource}} 변수를 써야 한다")
        for t in p.get("targets", []):
            e = t.get("expr", "")
            check(bool(e.strip()), f"{where}: 빈 expr")
            exprs.append(e)
            check_expr_syntax(e, where)
            check(t.get("datasource", {}).get("uid") == "${datasource}",
                  f"{where}: target datasource 불일치")
        fc = p.get("fieldConfig", {}).get("defaults", {})
        check(bool(fc.get("unit")), f"{where}: unit 누락")
        if p["type"] in ("stat", "timeseries"):
            steps = fc.get("thresholds", {}).get("steps", [])
            check(len(steps) >= 1 and steps[0].get("value") is None,
                  f"{where}: thresholds 첫 단계는 value=null(기저)이어야 한다")
    check(len(ids) == len(set(ids)), "패널 id 중복")
    return {"exprs": exprs, "panels": panels}


# ---------------------------------------------------------------------------
# 4) 교차 검증: 알람 ↔ 대시보드 ↔ 계약
# ---------------------------------------------------------------------------
def validate_cross(rules: dict, dash: dict) -> None:
    dash_metrics: set[str] = set()
    for e in dash.get("exprs", []):
        dash_metrics |= metrics_in(e)
    for _, r in rules.get("alerts", []):
        for m in metrics_in(r.get("expr", "")):
            check(m in dash_metrics,
                  f"알람 {r['alert']} 의 메트릭 {m} 이 대시보드에 없다(화면과 알람이 따로 논다)")

    # 계약에 정의된 모든 메트릭이 실제로 어딘가에서 쓰이는지(죽은 계약 방지)
    used = set()
    for _, r in rules.get("alerts", []):
        used |= metrics_in(r.get("expr", ""))
    used |= dash_metrics
    for m in METRIC_CONTRACT:
        check(m in used, f"계약 메트릭 {m} 이 알람/대시보드 어디에도 쓰이지 않는다")


# ---------------------------------------------------------------------------
# 5) 선택: 개인정보/금지 문자열 검사 (목록은 저장소 밖에서 받는다)
# ---------------------------------------------------------------------------
def validate_denylist() -> None:
    deny_file = os.environ.get("MINIDATA_DENY")
    if not deny_file or not pathlib.Path(deny_file).exists():
        print("· denylist 검사 건너뜀 (MINIDATA_DENY 미설정)")
        return
    tokens = [t.strip() for t in pathlib.Path(deny_file).read_text(encoding="utf-8").splitlines()
              if t.strip() and not t.startswith("#")]
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix in {".png", ".jpg", ".pdf", ".zip"}:
            continue
        if ".git" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for token in tokens:
            check(token.lower() not in text.lower(),
                  f"{path.relative_to(ROOT)} 에 금지 문자열 발견({len(token)}자)")
    print(f"· denylist 검사: 토큰 {len(tokens)}개로 전체 파일 검사")


def main() -> int:
    spec = validate_cluster()
    rules = validate_rules()
    dash = validate_dashboard()
    if not errors:
        validate_cross(rules, dash)
    validate_denylist()

    print(f"· Cluster  : instances={spec.get('instances')}, "
          f"anti-affinity={spec.get('affinity', {}).get('podAntiAffinityType')}, "
          f"backup={spec.get('backup', {}).get('target')}")
    print(f"· Alerts   : {len(rules.get('alerts', []))}종 "
          f"(critical={sum(1 for _, r in rules.get('alerts', []) if r['labels']['severity'] == 'critical')})")
    print(f"· Dashboard: panels={len(dash.get('panels', []))}")

    if errors:
        print(f"\n✗ 검증 실패 {len(errors)}건")
        for e in errors:
            print("  -", e)
        return 1
    print("\n✓ 검증 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
