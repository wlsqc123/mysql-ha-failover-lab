# Aurora writer 전환 실험 도구

상태: 코드와 로컬 예행 완료. **Aurora에서는 아직 실행하지 않았습니다.**

지급 요청을 보내는 도중 writer를 전환하고, 커밋마다 어느 서버가 처리했는지 기록합니다. 전환을 요청한 뒤에도 기존 writer가 잠시 커밋할 수 있으므로, 새 writer가 처리한 첫 커밋을 쓰기 재개로 판정합니다.

## 로컬 예행

InnoDB Cluster 3노드에서 `group_replication_set_as_primary`로 전환합니다. AWS에 접근하지 않습니다.

```sh
docker compose build workload
docker compose run --rm workload python -m workload.setup
docker compose run --rm workload python -m workload.aurora_failover --provider local
```

2026-12-26에 2회 실행했습니다. 두 번 모두 1,600건이 지급됐고 3개 노드에서 누락·중복·잔액 불일치는 0건이었습니다. 요청 후 기존 writer가 처리한 커밋이 회차마다 2건 있었습니다. 계획된 전환이므로 쓰기 재개 0.67초, 0.68초는 SIGKILL 실험이나 Aurora 결과와 비교하지 않습니다.

## Aurora 실행

`LAB_ADMIN_USER`, `MYSQL_ROOT_PASSWORD`(Aurora 관리자 비밀번호), `LAB_APP_PASSWORD`가 필요합니다. `lab_app` 계정은 먼저 만들고, `workload.setup`은 `LAB_DB_HOST`와 `LAB_DB_PORT=3306`을 지정해 실행합니다.

```sh
docker compose run --rm -e LAB_ADMIN_USER workload python -m workload.aurora_failover --provider aurora --cluster-id aurora-lab
python -m workload.analyze_aurora results/aurora-failover-*
```

필요한 IAM 권한은 `rds:DescribeDBClusters`, `rds:DescribeDBInstances`, `rds:DescribeEvents`, `rds:FailoverDBCluster`입니다. EC2의 컨테이너가 역할 자격 증명을 받으려면 인스턴스 메타데이터의 hop limit이 2여야 합니다.

writer가 1대가 아니거나 `available`이 아닌 인스턴스가 있으면 전환하지 않고 종료합니다. 두 번째 명령은 회차별 요약의 중앙값과 범위를 출력하며, 실패한 회차 수도 함께 표시합니다.

## 기존 실험과 달라진 점

- 서버 ID 조회 때문에 요청마다 쿼리가 1개 늘어납니다. `--track-server`를 쓰지 않는 기존 실험에는 추가되지 않습니다.
- 재시도 대상에 1836(읽기 전용 모드)을 추가했고, 오류 기록에 `errno`를 남깁니다.
- 드라이버가 연결 유실(2013)을 번호 없는 예외로 감싸면 재시도 없이 실패하던 문제를 고쳤습니다. 원인 예외까지 확인해 번호를 찾습니다.

## 테스트 중 확인한 로컬 장애 전환 지연

2026-12-26 새 클러스터에서 Primary를 SIGKILL했을 때 기존 22.8초보다 오래 걸렸습니다. 수정 전 코드에서도 나타나 이번 변경과는 무관합니다.

| 조건 | 새 Primary 선출 | 이후 동작 |
|---|---:|---|
| Docker 이름 조회, 이번 코드 2회 | 약 103초 | 쓰기가 8초씩 반복해서 멈춤. 제한 180초 초과 |
| Docker 이름 조회, 수정 전 코드 1회 | 약 27초 | 쓰기가 8초씩 반복해서 멈춤 |
| `extra_hosts`와 고정 IP, 40회 재시도 1회 | 약 23초 | 긴 정지 없음. 쓰기 공백 32초라 재시도 한도 초과로 FAIL |
| `extra_hosts`와 고정 IP, 120초 예산 1회 | 측정 안 함 | 쓰기 공백 약 32초, 1,600건 지급 PASS |

종료한 노드의 이름 조회는 실패하기까지 16초가 걸렸습니다. 이름을 고정하자 반복 정지가 사라졌으므로 이름 조회 지연이 유력한 원인입니다. 조건별 1~2회 관측입니다. 이후 `docker-compose.yml`에 반영하고 [5회 재측정](primary-failover.md)했습니다.
