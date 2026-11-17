# vibe-code Kubernetes 发布与回滚 SOP

> 适用范围：当前单节点 k8s-master 实验环境，namespace 为 `vibe-code`；PostgreSQL、Redis、API（1 副本）、Worker（2 副本），GHCR 私有镜像，containerd，Ubuntu Nginx 反向代理。
>
> 本文整理自 2026-11-17 的实际发布。曾成功部署 `a36125da7f3390a90799a79c0919b778a8c4b3c1` 并迁移至 `20261114_0015`。**这些版本仅用于历史定位，不是下一次发布目标。**
>
> 核心原则：**锁定 Workflow 的 SHA → 检查数据库变更 → 镜像可用 → 必要时备份、迁移 → Worker/API 滚动更新 → 验收**。不得在未知副作用状态下强制重放任务，也不得删除 PostgreSQL、Redis 或附件 PVC 来修复发布。

## 0. 发布类型和数据库备份策略

| 变更 | 本次是否额外手动备份 | 是否迁移 |
| --- | --- | --- |
| Prompt / AgentRuntime / MCP / 前端 / 普通 API、Worker 代码 | 有可靠近期自动备份时，通常不必 | 没有新 migration 则跳过 |
| 新增向后兼容表、列、索引 | 建议，本项目默认备份 | 是 |
| 删除/重命名列、数据修正或不可逆变更 | **必须**，并验证恢复方案 | 是；提前评估停机及兼容性 |
| 无可靠近期备份或高风险部署 | **必须** | 按具体变更决定 |

**“不必每次手动备份”不是不做备份。** PostgreSQL 应有独立的定期备份、异机保存、保留策略与定期恢复演练。Kubernetes 的 Deployment 回滚只恢复容器版本，**不会自动恢复数据库 Schema 和数据**。

发布前先处理执行中的 Agent 任务、用户确认与未知工具副作用；对 Worker 滚动更新不能承诺完全无中断。特别是破坏性 Schema 变更，应安排维护窗口，不能假设新旧程序可短暂混跑。

## 1. 检查基线并锁定镜像版本

在 `k8s-master` Bash 中：

```bash
export NS=vibe-code
kubectl get nodes
kubectl get pods -n "$NS" -o wide
kubectl get deployment vibe-code-api vibe-code-worker -n "$NS" \
  -o custom-columns='NAME:.metadata.name,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[0].image'
kubectl get pvc -n "$NS"
kubectl get svc -n "$NS"
```

确认 PostgreSQL、Redis、API、Worker 正常，附件 PVC `vibe-code-attachments` 是 Bound；API 和 Worker 共享 `/app/.codeagent-attachments`。不要在每次发布时重建附件卷。当前 `local-path` + RWO 只针对已验证的单节点环境；跨节点时需换用合适的共享存储。

打开 GitHub Actions 手动触发构建：

https://github.com/ANYIXUA/vibe-code/actions/workflows/image-ghcr.yml

仓库工作流 `.github/workflows/image-ghcr.yml` 使用 `workflow_dispatch`：**提交 main 不等于自动构建镜像**。确认该次 Build vibe-code Image 工作流成功，并从运行详情抄下**实际构建的完整 40 位 Commit SHA**。仓库 main 可能已继续变化，不应推测 SHA。

```bash
export NEW_SHA='替换为本次Workflow实际构建的40位SHA'
export NEW_IMAGE="ghcr.io/anyixua/vibe-code:sha-$NEW_SHA"
export SHORT_SHA=$(printf '%s' "$NEW_SHA" | cut -c1-8)
printf '%s\n' "$NEW_IMAGE"
```

后续所有操作复用同一个 `NEW_IMAGE`。若需只发布某个提交，应确保 Actions 构建的正是这个提交，不应仅靠选择 main 的名字判断。

## 2. 镜像获取：正常拉取 / 故障回退导入

正常情况下 Kubernetes 通过 Secret `ghcr-auth` 拉 GHCR 镜像，不需要人为导入。

若出现 `ErrImagePull` / `ImagePullBackOff`，先检查 Pod Events：

```bash
kubectl describe pod POD_NAME -n "$NS"
sudo journalctl -u containerd --since '15 minutes ago' --no-pager | tail -80
sudo journalctl -u kubelet --since '15 minutes ago' --no-pager | tail -80
df -h /
```

2026-11-17 曾遇到 containerd `2.2.1` 拉取过程中 `no progress in 5m0s`，在读取部分镜像内容后取消；同时不带认证的 `sudo docker pull` 报 `unauthorized`。当时使用**Kubernetes Secret 作为临时 Docker 认证文件**，先通过 Docker 下载，再导入 containerd 成功。

```bash
TMP_DOCKER_CONFIG=$(mktemp -d)
chmod 700 "$TMP_DOCKER_CONFIG"

kubectl get secret ghcr-auth -n "$NS" \
  -o jsonpath='{.data.\.dockerconfigjson}' \
  | base64 -d > "$TMP_DOCKER_CONFIG/config.json"
chmod 600 "$TMP_DOCKER_CONFIG/config.json"

# 不要将 config.json 打印、上传日志或提交 Git
sudo docker --config "$TMP_DOCKER_CONFIG" pull "$NEW_IMAGE"

# Docker pull 成功后，再导入 Kubernetes 所用的 containerd
set -o pipefail
sudo docker save "$NEW_IMAGE" | sudo ctr -n k8s.io images import -
sudo ctr -n k8s.io images ls | grep -F "$NEW_IMAGE"

rm -rf -- "$TMP_DOCKER_CONFIG"
unset TMP_DOCKER_CONFIG
```

如中途失败，应尽快删除临时认证目录，再排查。切勿将 `config.json` 内容发到聊天或提交仓库。

容器镜像的 `imagePullPolicy` 为 `IfNotPresent` 时才会优先使用已导入的同名镜像；如配置为 `Always`，需另行确认仓库拉取行为。镜像导入是**当前节点**的本地状态，多节点必须逐节点解决镜像可达性。不要为了镜像拉取问题直接重启正在承载数据库和 API 的 containerd。

代理连接自检（代理 IP 与端口需按现场核对）：

```bash
sudo systemctl show containerd -p Environment
sudo docker info | grep -i -A3 proxy
curl --proxy http://192.168.130.1:10101 \
  --connect-timeout 5 --max-time 15 -sS -o /dev/null \
  -w 'GHCR HTTP %{http_code}\n' https://ghcr.io/v2/
```

`401` 说明该 Registry 端点可达、需要认证，**不代表镜像文件层一定能成功下载**。

## 3. 仅数据库变更时：备份、迁移、验证

**纯代码发布且没有 Schema/数据变更：跳过整个第 3 节，直接执行第 4 节。** 上线前应审阅目标提交与当前部署提交的变更，尤其 `alembic/versions/`、数据模型与数据修正脚本。

### 3.1 备份 PostgreSQL

```bash
mkdir -p "$HOME/vibe-code-backups"
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="$HOME/vibe-code-backups/postgres-before-$SHORT_SHA-$STAMP.dump"

if kubectl exec -n "$NS" postgres-0 -- \
  sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  > "$BACKUP" && test -s "$BACKUP"; then
  echo "Backup: $BACKUP"
else
  echo 'Backup failed; STOP release' >&2
  exit 1
fi
```

归档校验可用同版本的 `pg_restore -l "$BACKUP"`，但更可靠的是隔离环境恢复演练。此前使用 `kubectl exec -i ... pg_restore -l` 将备份重定向到 stdin 时出现卡住，**不要用它作为优先校验方式**。完成校验、确保备份可访问后再迁移。

### 3.2 使用新镜像创建独立 Migration Job

历史迁移 Job 为 `vibe-code-migrate-593e02d`、`vibe-code-migrate-a36125d`。**每个迁移版本使用唯一 Job 名称**，不重用相同名字、不并行运行多个 Alembic Job，也不要依赖可能丢失的 `/tmp/vibe-code-migrate-0014.yaml`。

以下模板按当前运行环境的 PostgreSQL Service/Secret 编写。应用前应确认本次代码的 Settings 仍接受这些环境变量。

```bash
JOB_NAME="vibe-code-migrate-$SHORT_SHA"
JOB_FILE="/tmp/$JOB_NAME.yaml"

cat > "$JOB_FILE" <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: $JOB_NAME
  namespace: $NS
spec:
  backoffLimit: 0
  template:
    spec:
      restartPolicy: Never
      imagePullSecrets:
        - name: ghcr-auth
      containers:
        - name: migration
          image: $NEW_IMAGE
          imagePullPolicy: IfNotPresent
          command: ["alembic", "upgrade", "head"]
          env:
            - name: POSTGRES_HOST
              value: "postgres"
            - name: POSTGRES_PORT
              value: "5432"
            - name: POSTGRES_DB
              value: "codeagent"
            - name: POSTGRES_USER
              value: "codeagent"
            - name: POSTGRES_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: postgres-auth
                  key: POSTGRES_PASSWORD
EOF

kubectl apply --dry-run=server -f "$JOB_FILE"
kubectl apply -f "$JOB_FILE"
kubectl get pods -n "$NS" -l "job-name=$JOB_NAME" -o wide
kubectl wait --for=condition=complete "job/$JOB_NAME" -n "$NS" --timeout=300s
kubectl logs "job/$JOB_NAME" -n "$NS" --tail=100
```

**若 `wait` 超时，不等于数据库迁移失败。** 先检查 `kubectl get pod` 和 `kubectl describe pod`；`ContainerCreating` / `ImagePullBackOff` 意味着 Alembic 可能还未启动。发生故障时不要直接重复创建 Job。

验证数据库真实版本：

```bash
kubectl exec -n "$NS" postgres-0 -- \
  sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT version_num FROM alembic_version;"'
```

**只有 Job Completed、版本号与目标 migration revision 一致，才能继续。** 此时旧 API 镜像不包含新迁移文件，故旧镜像内 `alembic current` 可能报告不认识新版本；优先查询数据库 `alembic_version`。

## 4. 备份 Deployment 配置、滚动更新 Worker → API

先记录旧镜像和 Deployment 配置：

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
mkdir -p "$HOME/vibe-code-backups"
kubectl get deployment vibe-code-api vibe-code-worker -n "$NS" -o yaml \
  > "$HOME/vibe-code-backups/deploy-before-$SHORT_SHA-$STAMP.yaml"
kubectl rollout history deployment/vibe-code-api -n "$NS"
kubectl rollout history deployment/vibe-code-worker -n "$NS"
```

在允许新旧应用与当前数据库短暂混跑的前提下：

```bash
kubectl set image deployment/vibe-code-worker worker="$NEW_IMAGE" -n "$NS"
kubectl rollout status deployment/vibe-code-worker -n "$NS" --timeout=300s

kubectl set image deployment/vibe-code-api api="$NEW_IMAGE" -n "$NS"
kubectl rollout status deployment/vibe-code-api -n "$NS" --timeout=300s
```

当前两个容器名称分别是 `worker`、`api`。任何一步异常都先停下，查看 `kubectl describe pod`、Pod 日志和探针事件。对于存在破坏性数据库变更的版本，不能套用此无维护窗口步骤，应制定兼容性及停机方案。

## 5. 端到端验收：API、附件、WebSocket、Nginx

```bash
kubectl get pods -n "$NS" -o wide
kubectl get deployment vibe-code-api vibe-code-worker -n "$NS" \
  -o custom-columns='NAME:.metadata.name,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[0].image'
kubectl exec -n "$NS" deployment/vibe-code-api -- alembic current
kubectl exec -n "$NS" deployment/vibe-code-api -- \
  python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/api/v1/ready', timeout=5); print(r.status, r.read().decode())"
```

此实验环境已有 Linux Nginx，代理 Kubernetes `vibe-code-api` Service。**更新 API/Worker 正常情况下不用重启 Nginx**；仅 Nginx 配置或 Service 上游地址/端口发生变化时才需检查配置并 `sudo nginx -t && sudo systemctl reload nginx`。

Windows 浏览器测试地址（以本机当前 IP 为准）：

```text
http://192.168.130.128:8080/console/
```

在 Ubuntu 上验证反代：

```bash
curl -i --max-time 10 http://192.168.130.128:8080/api/v1/ready
sudo tail -50 /var/log/nginx/vibe-code-error.log
```

人工验收：登录成功；新建普通 Agent 任务；观察 WebSocket 实时事件；上传小型 TXT/PDF/ZIP 验证解析、文件共享和来源引用；检查 Worker 日志与任务终态。附件路径已使用共享 PVC，不能只检查 API 上传 HTTP 成功。

注意当前 Linux Nginx 使用局域网 HTTP，仅适用于受控实验环境，**不得未经 TLS、身份边界和网络限制直接开放到公网**。单副本 API 滚动更新与 WebSocket 长连接仍可能出现短暂重连，不能保证绝对零中断。

## 6. 回滚原则

如果新镜像导致启动或业务故障，先暂停新任务、收集日志并核对是否产生工具副作用；可尝试：

```bash
kubectl rollout history deployment/vibe-code-api -n "$NS"
kubectl rollout history deployment/vibe-code-worker -n "$NS"
kubectl rollout undo deployment/vibe-code-api -n "$NS"
kubectl rollout undo deployment/vibe-code-worker -n "$NS"
kubectl rollout status deployment/vibe-code-api -n "$NS"
kubectl rollout status deployment/vibe-code-worker -n "$NS"
```

**警告**：`rollout undo` 仅回滚 Kubernetes Pod Template（包括镜像），**不会回滚 Alembic 和现有数据**。在已迁移 Schema 与旧版代码不兼容时，不要直接回滚旧镜像；需要评估应用修复版、兼容迁移或经验证的数据恢复。不要直接执行 `alembic downgrade` 或覆盖线上数据库，尤其是已经产生新数据时。

历史的 Error/Completed Migration Job 通常只作审计证据；不要因为旧 Job 显示 Error 就重放已成功的新迁移。

## 7. 发布记录模板

每次发布至少记录：

| 字段 | 填写 |
| --- | --- |
| 发布日期、操作者 | |
| GitHub Actions run URL、提交 SHA | |
| 新镜像名称与 digest | |
| 原 API/Worker 镜像 | |
| 数据库变更判断：无 / 兼容 / 破坏性 | |
| 备份：不需额外备份（注明定期备份）/ 文件路径与验证 | |
| Migration Job 与最终 Alembic revision（如适用） | |
| Worker/API Rollout 结果 | |
| Nginx / HTTP Ready / WebSocket / 上传验收 | |
| 已知问题及回滚方案 | |

### 2026-11-17 故障记录（已解决）

- 新提交 `a36125da` 增加附件能力与 `20261114_0015` 迁移，需要 API/Worker 共享附件 PVC。
- 原错误：误用 `kubectl set volume --add`，标准 kubectl 不支持；改用 `kubectl patch --type=strategic`，最终 API 写文件、Worker 读文件成功。
- 镜像拉取失败：containerd 记录 `no progress in 5m0s`，Pod `ImagePullBackOff`；`sudo docker pull` 初次返回 `unauthorized`。
- 解决：复用 `ghcr-auth` Secret 生成临时 Docker 凭据；`sudo docker --config ... pull` 成功；`sudo docker save | sudo ctr -n k8s.io images import -` 成功。
- 最终：Migration Job Completed、Alembic `20261114_0015 (head)`，API 1/1、Worker 2/2、PostgreSQL 和 Redis 运行正常；Nginx 常驻代理，无须每次发布重启。
