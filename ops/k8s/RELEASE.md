# vibe-code｜Kubernetes 标准版本发布 SOP

> 适用环境：Ubuntu `k8s-master` 单节点 Kubernetes、namespace `vibe-code`；API 1 副本、Worker 2 副本；PostgreSQL、Redis、共享附件 PVC；镜像托管在 GHCR，节点使用 containerd，Nginx 常驻反向代理。
>
> 本手册是**日常版本发布操作流程**。示例中不固定任何旧提交 SHA。正常发布不用重建 Kubernetes、PVC 或 Nginx，也**无需为没有数据库变更的代码发布创建 Migration Job**。
>
> 执行顺序：**GitHub Actions 构建 → 确认 40 位 SHA → Docker 拉取 → 导入 containerd → （必要时数据库备份/迁移）→ Worker 滚动更新 → API 滚动更新 → 验收**。

## 1. 选择发布类型

| 发布内容 | 额外手动备份数据库 | Alembic Migration Job |
| --- | --- | --- |
| AgentRuntime、MCP、Prompt、前端、普通 API/Worker 逻辑 | 有可靠的近期定期备份时，通常不需要 | 不需要 |
| 有新增 Alembic revision（新增表、列、索引等） | 建议执行 | 需要 |
| 数据修正、删除/重命名字段、非兼容数据库变化 | 必须备份并确认恢复方案 | 需要，另行评估停机与兼容性 |

所有环境仍需有**定期备份和恢复演练**。发布前确认没有不可安全中断的 Agent 任务、用户确认或未知工具副作用；Worker 滚动发布可能涉及短暂任务接管。

## 2. GitHub Actions 构建本次镜像

工作流：在仓库的 **Actions** 页面运行 **Build vibe-code Image**（`.github/workflows/image-ghcr.yml`）。

1. 在 GitHub Actions 里选择 **Run workflow** → `main` → **Run workflow**。
2. 等待 **Build and push** 结束，并确认该次 Workflow Run 为绿色成功。
3. 从**该次运行的 Commit SHA / headSha**复制完整 **40 位 SHA**，不要从镜像 Digest 代替，也不要把标签前缀 `sha-` 复制进去。
4. 工作流以 `ghcr.io/<GitHub 用户或组织>/vibe-code:sha-<完整40位SHA>` 推送镜像。注意：代码推送到 `main` **不会自动触发**这个手动工作流。

在发布节点 Bash 中设置发布变量（填写镜像仓库所属用户或组织，并更新 `NEW_SHA`）：

```bash
export NS=vibe-code
export GHCR_OWNER='replace-with-your-github-owner'
export NEW_SHA='在这里粘贴本次成功Workflow的40位SHA'
[[ "$NEW_SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "NEW_SHA 必须是40位SHA，且不包含 sha-"; false; }

export SHORT_SHA="${NEW_SHA:0:8}"
export NEW_IMAGE="ghcr.io/${GHCR_OWNER}/vibe-code:sha-$NEW_SHA"
printf 'Deploying: %s\n' "$NEW_IMAGE"
```

先查看当前部署基线，并记下旧镜像：

```bash
kubectl get pods -n "$NS" -o wide
kubectl get deployment vibe-code-api vibe-code-worker -n "$NS" \
  -o custom-columns='NAME:.metadata.name,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[0].image'
kubectl get pvc -n "$NS"
```

请确认 PostgreSQL、Redis、API、Worker 正常，`vibe-code-attachments` PVC 处于 `Bound`。不要在普通发布中创建或删除存储卷。

## 3. 判断是否存在数据库变更

审阅**当前运行版本到本次 `NEW_SHA`**的代码差异，至少检查：

- `alembic/versions/` 是否新增或更改迁移文件
- 数据库模型、数据初始化/修正脚本是否存在需要执行的 Schema 或数据变化
- 新旧 API / Worker 与数据库能否在滚动更新期间短暂兼容

本地仓库已包含这两个提交时，可使用：

```bash
# 在正确的 vibe-code Git 仓库目录执行；先 git fetch origin main
git diff --name-only <当前运行版本SHA> "$NEW_SHA" -- alembic/versions/ app/db/
```

**没有数据库变更：直接执行第 4 节，然后跳过第 5 节。**

**涉及数据库变更：执行第 4 节准备好镜像，再执行第 5 节，完成后才执行第 6 节。**

## 4. 通过 Docker 拉取并导入 Kubernetes containerd

这是当前环境已验证的镜像准备流程。复用命名空间中的 `ghcr-auth` Secret，**不输出认证内容**。

```bash
TMP_DOCKER_CONFIG=$(mktemp -d)
chmod 700 "$TMP_DOCKER_CONFIG"

kubectl get secret ghcr-auth -n "$NS" \
  -o jsonpath='{.data.\.dockerconfigjson}' \
  | base64 -d > "$TMP_DOCKER_CONFIG/config.json"
chmod 600 "$TMP_DOCKER_CONFIG/config.json"

sudo docker --config "$TMP_DOCKER_CONFIG" pull "$NEW_IMAGE"
```

确认 `docker pull` 成功后：

```bash
set -o pipefail
sudo docker save "$NEW_IMAGE" | sudo ctr -n k8s.io images import -
sudo ctr -n k8s.io images ls | grep -F "$NEW_IMAGE"
```

确认镜像已导入，再立即删除临时凭据：

```bash
rm -rf -- "$TMP_DOCKER_CONFIG"
unset TMP_DOCKER_CONFIG
```

**重要约束：** 本流程只向**当前节点**的 containerd 导入镜像。当前为单节点环境；以后如果增加节点，应确保各目标节点都能使用该镜像。

检查 Deployment 镜像拉取策略，预期为 `IfNotPresent`：

```bash
kubectl get deployment vibe-code-api vibe-code-worker -n "$NS" \
  -o jsonpath='{range .items[*]}{.metadata.name}{": "}{.spec.template.spec.containers[0].imagePullPolicy}{"\n"}{end}'
```

`IfNotPresent` 会优先复用本地同名镜像；`Always` 仍可能联系仓库。后续部署使用同一 `NEW_IMAGE`，不要混用不同提交的镜像。

## 5. 可选：数据库备份与 Alembic 迁移

**仅在第 3 节判定有数据库变更时执行；普通代码版本完全跳过本节。**

### 5.1 PostgreSQL 备份

```bash
mkdir -p "$HOME/vibe-code-backups"
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="$HOME/vibe-code-backups/postgres-before-$SHORT_SHA-$STAMP.dump"

if kubectl exec -n "$NS" postgres-0 -- \
  sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  > "$BACKUP" && test -s "$BACKUP"; then
  echo "Backup created: $BACKUP"
else
  echo 'Backup failed; stop release' >&2
  false
fi
```

可在安装了 PostgreSQL 客户端的主机上用 `pg_restore -l "$BACKUP"` 检查归档可读性；更高要求的环境应在隔离实例进行恢复验证，并将备份复制到可靠的异机存储。

### 5.2 创建一次性 Migration Job

每个发布 SHA 对应**一个唯一 Job**；先检查是否已有相同 Job，避免重复运行：

```bash
JOB_NAME="vibe-code-migrate-$SHORT_SHA"
JOB_FILE="/tmp/$JOB_NAME.yaml"
kubectl get job "$JOB_NAME" -n "$NS" --ignore-not-found
```

确认尚未运行过本次 Migration Job 后，再生成：

```bash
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
      # 避免 Kubernetes Service 自动注入 REDIS_PORT=tcp://... 与 Pydantic int 配置冲突
      enableServiceLinks: false
      imagePullSecrets:
        - name: ghcr-auth
      containers:
        - name: migration
          image: $NEW_IMAGE
          imagePullPolicy: IfNotPresent
          command: ["alembic", "upgrade", "head"]
          env:
            # Alembic 会加载完整 Settings，Redis 配置也需是合法值
            - name: REDIS_HOST
              value: "redis"
            - name: REDIS_PORT
              value: "6379"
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

# 等待 Job 成功；失败或超时则输出诊断信息，不继续发布
if kubectl wait --for=condition=complete "job/$JOB_NAME" -n "$NS" --timeout=300s; then
  kubectl logs "job/$JOB_NAME" -n "$NS" --tail=100
else
  echo "Migration Job 未成功，停止发布并排查" >&2
  kubectl get pods -n "$NS" -l "batch.kubernetes.io/job-name=$JOB_NAME" -o wide
  kubectl describe job "$JOB_NAME" -n "$NS"
  kubectl logs "job/$JOB_NAME" -n "$NS" --tail=100 --all-containers=true || true
  false
fi
```

检查数据库当前版本，必须与目标迁移修订号一致：

```bash
kubectl exec -n "$NS" postgres-0 -- \
  sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT version_num FROM alembic_version;"'
```

**只有迁移 Job 成功完成且 Schema 版本核对一致，才继续发布应用。** 本节适用于向后兼容的迁移；对非兼容变更需单独设计维护窗口和执行顺序。

## 6. Worker → API 滚动更新

首次启用旧镜像清理时，在 `k8s-master` 从本仓库安装发布脚本和定时任务。脚本需要 Python 3.9+、`kubectl`、`docker`、`ctr` 和 `crictl`。

```bash
sudo install -D -m 0644 ops/k8s/release_images.py /usr/local/lib/vibe-code/release_images.py
sudo install -m 0644 ops/k8s/vibe-code-image-cleanup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vibe-code-image-cleanup.timer
```

定时任务默认读取 `/etc/kubernetes/admin.conf`。如果集群配置文件在其他位置，在 `/etc/default/vibe-code-image-cleanup` 中设置 `KUBECONFIG`，并在下方发布命令使用同一路径。该配置需要能读取全命名空间的工作负载。

保存当前 Deployment 定义作为发布记录：

```bash
mkdir -p "$HOME/vibe-code-backups"
STAMP=$(date +%Y%m%d-%H%M%S)
kubectl get deployment vibe-code-api vibe-code-worker -n "$NS" -o yaml \
  > "$HOME/vibe-code-backups/deploy-before-$SHORT_SHA-$STAMP.yaml"
```

通过宿主机脚本发布。脚本先更新 Worker，再更新 API。两个滚动更新结束并通过 API 就绪检查后，才登记本次替换下来的镜像。

```bash
sudo env KUBECONFIG=/etc/kubernetes/admin.conf \
  /usr/bin/python3 /usr/local/lib/vibe-code/release_images.py deploy "$NEW_IMAGE"
```

旧镜像默认在发布成功 **24 小时后**进入清理范围，单次发布可用 `--retention-hours 48` 调整。定时任务每 5 分钟检查一次，主机重启后会补查到期记录。它逐个检查 Docker 和 containerd 的 `k8s.io` 命名空间，只删除本次发布实际替换的 `vibe-code:sha-…` 本地镜像。运行中的容器和工作负载仍引用的版本会保留，清理失败会在下次检查时重试。GitHub 镜像和 Kubernetes 回滚记录会保留。

```bash
systemctl list-timers vibe-code-image-cleanup.timer
sudo journalctl -u vibe-code-image-cleanup.service -n 50
```

普通版本发布期间，Nginx **不需要**重启或重新加载。

## 7. 发布验收

```bash
kubectl get pods -n "$NS" -o wide
kubectl get deployment vibe-code-api vibe-code-worker -n "$NS" \
  -o custom-columns='NAME:.metadata.name,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[0].image'

kubectl exec -n "$NS" deployment/vibe-code-api -- \
  python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/api/v1/ready', timeout=5); print(r.status)"
```

预期 API 为 `1/1`、Worker 为 `2/2`，镜像都是 `$NEW_IMAGE`，API `/api/v1/ready` 返回 HTTP `200`。

Nginx 作为**常驻反向代理**，正常 Deployment 发布不需要重启；在 Ubuntu 验证：

```bash
export K8S_NODE_IP='replace-with-your-node-ip'
curl -i --max-time 10 "http://${K8S_NODE_IP}:8080/api/v1/ready"
```

Windows 控制台（IP 按当前虚拟机网络为准）：

```text
http://<K8S_NODE_IP>:8080/console/
```

人工验收：登录、普通 Agent 任务、WebSocket 实时事件、文件上传（TXT/PDF/ZIP）、附件解析及最终回答。根据本次代码改动重点补充专项回归。

## 8. 回滚与发布记录

可用 `kubectl rollout history` 查看 Deployment 版本。纯应用变更且数据库兼容时，确认目标镜像仍可用。如果本地已清理，先用第 4 节的流程从 GHCR 拉取并重新导入。使用同一把发布锁执行回滚：

```bash
kubectl rollout history deployment/vibe-code-api -n "$NS"
kubectl rollout history deployment/vibe-code-worker -n "$NS"

sudo env KUBECONFIG=/etc/kubernetes/admin.conf flock /var/lib/vibe-code-release/release.lock \
  bash -c 'set -e
    kubectl rollout undo deployment/vibe-code-api -n vibe-code
    kubectl rollout undo deployment/vibe-code-worker -n vibe-code
    kubectl rollout status deployment/vibe-code-api -n vibe-code --timeout=300s
    kubectl rollout status deployment/vibe-code-worker -n vibe-code --timeout=300s'
```

**回滚 Deployment 不会回滚 PostgreSQL 数据和 Alembic Schema。** 数据库已变化时，先确认旧应用与新 Schema 兼容，禁止未经评估直接执行 `alembic downgrade`。

每次发布至少保留：发布日期、Workflow Run 链接、40 位 SHA、镜像 Digest、原镜像、是否有 DB 变更及备份/迁移结果、Rollout 状态、Nginx/HTTP/WebSocket/附件验收结果。

---

## 附录 A. 已知发布问题：Alembic Migration Job 的 Redis 配置冲突（2026-11-17）

> 本附录用于留存故障特征与防复发措施；第 1～8 节仍为标准发布主流程。本次日志能确定的是 **Pydantic 配置解析失败**；Kubernetes Service 自动注入冲突是高度吻合的原因，最终需通过运行环境核实。下列防护配置已写入第 5.2 节模板，修复效果仍需以迁移 Job 成功完成为准。

**现象：** 执行 `kubectl apply -f "$JOB_FILE"` 后 Job 已创建，但 `kubectl wait --for=condition=complete ... --timeout=300s` 长时间没有输出；检查发现 Job `Failed 0/1`、Pod `Error`。这并非 `kubectl` 卡死，而是在等待未能成功的 Job。

**关键报错：**

```text
alembic upgrade head
  -> alembic/env.py
  -> load_database_settings()
  -> load_settings()
  -> Settings()
pydantic_core.ValidationError: 1 validation error for Settings
redis_port
  Input should be a valid integer, unable to parse string as an integer
```

**根因与风险：** Alembic 只负责 PostgreSQL 迁移，但启动时调用了完整的 `Settings()`，因此也会校验 Redis 配置。Kubernetes 默认可能为已有的 Redis Service 自动注入 `REDIS_PORT=tcp://<ClusterIP>:6379`；它是字符串而不是应用要求的整数端口 `6379`，可触发本次校验失败。此时堆栈停在配置初始化，并不能据此判断数据库迁移 SQL 已执行。不要把 Job 创建成功或 `kubectl wait` 仍在等待误认为迁移成功。

**处理与防复发：**

1. 在 Migration Job 的 `spec.template.spec` 中设置 `enableServiceLinks: false`，阻止自动注入 Service 变量；继续使用 `redis`、`postgres` 作为 Kubernetes DNS 服务名，不影响集群 DNS。
2. 在 Job `env` 中显式指定 `REDIS_HOST=redis`、`REDIS_PORT="6379"`（以及现有 PostgreSQL 配置），避免依赖隐式默认值。API、Worker 如有同类配置冲突，分别评估并在其 Pod 模板中采取同样措施。
3. 失败时先检查日志和环境配置；Job 的 Pod 模板不可原地更改。确认失败阶段、数据库迁移状态和目标镜像后，再删除**本次失败的 Job**并按第 5.2 节重新创建；不要删除 PostgreSQL、PVC 或其它已成功的历史 Job。
4. 仅在 `Job Complete`、迁移日志正常且 `alembic_version` 与目标 revision 一致后，才继续 Worker → API 滚动发布。

**排查命令：**

```bash
kubectl get jobs -n "$NS"
kubectl get pods -n "$NS" -l "batch.kubernetes.io/job-name=$JOB_NAME" -o wide
kubectl logs "job/$JOB_NAME" -n "$NS" --tail=100 --timestamps
kubectl describe job "$JOB_NAME" -n "$NS"
kubectl get events -n "$NS" --sort-by=.lastTimestamp | tail -30
```

## 快速索引

- **普通代码发布**：第 2 → 3（确认无 DB 变更）→ 4 → 6 → 7。
- **数据库变更发布**：第 2 → 3 → 4 → 5 → 6 → 7。
- **Nginx**：正常发布无操作；只有修改 Nginx 自身配置或 Kubernetes Service 上游地址/端口时，才执行 `sudo nginx -t && sudo systemctl reload nginx`。
