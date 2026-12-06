# k8s-chaos — Claude Code용 카오스 엔지니어링 스킬

내 Kubernetes 네임스페이스에서 **안전한** 카오스 엔지니어링 한 바퀴를 Claude Code로 돌립니다.

```
/k8s-chaos:chaos-plan      의존성 파악, 가설을 chaos.toml 에 작성           (조회만)
/k8s-chaos:chaos-run       영향 범위 표시 → 승인 → 주입 → 관찰 → 자동 복구
/k8s-chaos:chaos-diagnose  별도의 읽기 전용 에이전트가 원인 분석 보고서 작성
/k8s-chaos:chaos-report    가설 대비 결과, 타임라인, 수정 전후 비교
```

[English README](README.md) ·
[![test](https://github.com/miginho12/k8s-chaos-skill/actions/workflows/e2e.yml/badge.svg)](https://github.com/miginho12/k8s-chaos-skill/actions/workflows/e2e.yml)

## 상태: 실험적 (v0.1)

범위를 일부러 좁게 잡은 도구입니다. dev 네임스페이스에서 카오스 실험을 안전하게 시작하는 용도이고,
Chaos Mesh나 Litmus를 대체하지 않습니다. 실제로 검증한 범위:

| 항목 | 방법 | 환경 |
|---|---|---|
| 안전장치(금지 네임스페이스, 시간 상한, `--yes`, 선택자·플래그 주입) | 단위 테스트 | CI, 모든 PR |
| 주입·복구 순서와 경쟁 상태(타이머 선행, 공용 잠금, 정시 복구) | 단위 테스트(kubectl 모킹) | CI, 모든 PR |
| `pod-delete`, `network-partition`, `scale-zero`: 주입 → 관찰 → 정시 복구 | e2e | kind 0.33(k8s 1.37, kindnet), x86_64 **와** arm64, 모든 PR |
| 관찰 프로세스 `kill -9` 후 분리 타이머의 복구 | e2e | 위와 같음 |
| `network-partition` 적용 확인 프로브 — `enforced` 경로 | e2e | kindnet |
| `network-partition` 적용 확인 프로브 — `not-enforced` 경로(즉시 복구, 실패 처리) | e2e | kind + Flannel(NetworkPolicy 미지원), x86_64, 모든 PR |
| 실제 애플리케이션 | 수동 | 단일 노드 k3s 홈랩(arm64): 스킬로 `pod-delete`, Redis 사례는 이 엔진의 전신인 프로토타입으로 실행 |
| `chaos-diagnose` 에이전트 | 수동 4회(프로토타입 2회는 평가 기록 있음, 플러그인 일반·블라인드) | 홈랩만 — Claude 인증이 필요해 CI 제외. 대부분 맞았지만 틀린 추측도 있었음(사례 문서 참고) |

**아직 검증 안 됨:** 멀티 노드·관리형 클러스터(EKS/GKE/AKS), 다른 CNI(Calico, Cilium),
GitOps 자동 복구 환경의 `scale-zero`(되돌려짐).
다른 환경에서 돌려 본 결과 공유를 환영합니다.

## 왜 만들었나

회복력 버그는 대부분 "의존성이 죽었을 때 앱이 어떻게 반응하는가"에 숨어 있습니다.
캐시를 거치는 헬스체크, 큐 연결이 필수인 기동, rate limiter 뒤에 있는 메트릭 엔드포인트 같은 것들입니다.
이런 버그는 의존성이 실제로 죽어야 드러납니다. 이 플러그인은 그 실험을 싸고 안전하게 반복할 수 있게 해 줍니다.

홈랩 k3s 클러스터에서 직접 돌린 실험에서 나왔습니다.
Redis를 끊자 API 전체가 CrashLoop에 빠졌고, 고친 뒤 같은 실험을 다시 돌려 재시작 0회를 확인했습니다.
→ [사례 문서](examples/case-study-redis-partition.md)

## 설치

```text
/plugin marketplace add miginho12/k8s-chaos-skill
/plugin install k8s-chaos@k8s-chaos-skill
```

필요한 것:
- **운영(prod)이 아닌** 네임스페이스에 접근할 수 있는 `kubectl`
- Python 3.11 이상
- 진단 기능을 쓰려면 `claude` CLI

## 안전 모델

안전장치는 모델에게 부탁하는 방식이 아니라 **코드와 RBAC로 강제**합니다.

- `chaos.py`가 `chaos.toml`을 직접 읽어 금지 네임스페이스를 거부합니다. `kube-system` 등은 항상 거부됩니다.
- 장애를 주입하기 **전에** **분리된 자동 복구 타이머**를 켜고 되돌릴 방법을 기록합니다.
  주입과 복구는 같은 잠금을 쓰므로 타이머가 어느 순간에 동작해도 장애가 남지 않습니다.
  관찰 프로세스를 `kill -9`로 강제 종료해도 타이머가 복구하는 것을 CI에서 검증합니다.
- 보호 네임스페이스(`abort_on_other_namespaces`)의 Pod가 NotReady가 되면 즉시 복구합니다.
- 진단 에이전트는 별도 `claude -p` 프로세스로 돌고, 읽기 전용 ServiceAccount의 단기 토큰만 씁니다.
  토큰은 환경변수로만 전달하고 디스크에는 쓰지 않습니다.
- 에이전트용 `bin/kc`는 `--kubeconfig`, `--token`, `--as`, `--context`, `-f` 등 우회 옵션을 거부합니다.
  출력 정리는 `grep`이나 `head` 대신 표준입력만 읽는 `bin/filt`로 합니다(이 명령들은 파일을 직접 읽을 수 있기 때문).
- 소스 코드 읽기를 허용해도 `.env*`, `*secret*`, `*.pem`, `*.key`, `.git/`는 읽을 수 없습니다.

## 실험 종류 (v0.1)

| 종류 | 내용 | 복구 |
|---|---|---|
| `network-partition` | 대상 Pod로 들어오는 트래픽을 NetworkPolicy로 차단. `restart_targets`를 켜면 기존 연결도 끊음 | 정책 삭제 |
| `pod-delete` | 대상 Pod 삭제 | 컨트롤러가 다시 생성 |
| `scale-zero` | Deployment/StatefulSet을 0으로 축소 | 기록해 둔 개수로 복원 |

`network-partition`은 NetworkPolicy를 지원하는 CNI가 필요합니다. 엔진이 **직접 확인**합니다:
주입 전후로 프로브 Pod(`busybox:1.36`, 비root)가 대상 Pod에 새 TCP 연결을 시도하고,
주입 후에도 연결되면 "앱이 버텼다"로 보이는 대신 즉시 복구하고 `not-enforced`로 실패합니다.
주입 전 프로브가 돌지 못하면(TCP 포트 없음 → `probe_port` 지정, 이미지 pull, 보안 정책)
실험은 계속되고 `state.json`에 `inconclusive`가 남습니다.

자세한 내용은 [README.md](README.md)와 [docs/design.md](docs/design.md)를 참고하세요.
