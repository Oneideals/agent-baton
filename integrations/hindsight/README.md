# 可选 Hindsight 本地服务

此目录是独立服务部署，不属于 BATON 的零依赖 runtime。BATON 的 CLI、lib、scripts 和 Hooks 仍只使用 Python 标准库。**安装 BATON 或执行默认 Recall 不会安装、启动或调用此服务。**

## 1. 独立安装与启动

把第三方环境和缓存放在仓库之外、专用的新目录。服务端测试版本为 Hindsight API slim 1.3.2、FlashRank 0.2.10、ONNX Runtime 1.32.0：

```bash
SERVICE_ENV="$HOME/.local/share/baton-hindsight-env"
SERVICE_CACHE="$HOME/.local/share/baton-hindsight-cache"
python3 -m venv "$SERVICE_ENV"
"$SERVICE_ENV/bin/python" -m pip install -r integrations/hindsight/requirements.txt

# 首次明确允许模型下载与初始化；不会读取 BATON 事件或自动摄入任何项目
"$SERVICE_ENV/bin/python" -I integrations/hindsight/service.py \
  --cache-root "$SERVICE_CACHE" --allow-model-downloads
# 缓存准备好之后，正常启动默认禁止模型下载
"$SERVICE_ENV/bin/python" -I integrations/hindsight/service.py --cache-root "$SERVICE_CACHE"
```

不要覆盖既有其他用途环境或缓存。初次部署会消耗模型／数据库下载流量、磁盘和内存；曾测隔离环境总体约 1.9 GB，实际以安装结果为准。默认 embedding 为本地 `intfloat/multilingual-e5-small`（384 维，E5 query / passage 前缀），reranker 为 `ms-marco-MultiBERT-L-12`。嵌入式 PostgreSQL 的首次原生组件初始化也可能需要下载，不应把 model-offline 选项理解成整个进程的网络沙箱。

服务仅监听 `127.0.0.1:18888`（可选 `::1` 和其他端口），固定单个 API worker，使用专用本地 pg0 数据库。显式 `--cache-root` 隔离模型、HOME 和数据库缓存，环境中的 Hindsight provider／model／database 选项被清除后重新设置；不使用远端数据库、LLM 或 observations。缓存根目录必须由当前用户独占（权限 `0700`）；在第三方导入前，继承的 Hub、tokenizer／Transformers（含旧版变量）、assets、Xet 和 XDG 缓存路径均被覆盖为该目录下的专用路径，不能通过设置 `HF_HUB_CACHE` 等变量改用外部共享缓存。在读取或校验 reranker 权重及第三方导入前，还会检查这些缓存目录及其现有内容的实际路径：拒绝逃出缓存根目录的符号链接（包括断链、祖先目录链接），允许始终留在根目录内的链接，例如 Hub snapshot 指向 blob 的正常缓存结构。Hub 和 Transformers 默认均为 model-offline，仅 `--allow-model-downloads` 显式解除。不要把它暴露到公网、多用户共享环境或绕过 BATON 的权限层。

首次模型下载失败应检查私有服务日志；不要改 BATON 默认路径来绕过失败，也不要给服务配置付费模型。

## 2. 独立评分适配

该缓存量化模型的同批 passage 会影响动态量化尺度，长度分批并非评分等价优化。服务使用 [标准库独立评分执行器](../../lib/baton_memory_rerank.py)，每次模型调用仅一个原始 query / passage，按有效长度最长优先调度，有限 worker 并发，活动调用全部结束后统一释放内存。

默认配置：`--pair-workers 4 --threads 2`。不截短正文、不改标签或融合权重。启动检查依赖版本、原 `_predict_sync` 源码 SHA-256 和已测试 reranker ONNX 权重 SHA-256；模型首次下载后也须在推理前通过权重校验。版本或模型变化即失败，不能未经回归直接放行。

适配是受测试、版本锁定的**进程内兼容 shim**，不是对 site-packages 的修改；停止后原行为不变。仍需推动上游支持批次独立的评分，届时以冻结评价集确认后替换 shim，而不是无限期跟踪私有实现。升级需同时核查接口、模型、取消、资源回收和排名质量。

只有显式 `--stats` 才保存诊断，文件必须是新文件，权限 `0600`，只含数值长度／数量／耗时，不包含 query 或正文。服务自身日志、数据库日志和备份仍须按私有数据管理。

## 3. BATON 侧保持默认关闭

启动服务并不会自动启用 BATON。还需要按 [集成指南](../../docs/runbooks/semantic-retrieval.md) 显式授权一个项目、同步索引，并在查询中使用 `--semantic`。

不会启用 Hindsight Reflect、自动事实提取、自动记忆回写、global 索引或直接 Hindsight MCP 接入。所有结果通过 BATON 当前来源、权限与门禁重新验证。

## 4. 验证

```bash
python3 -m pytest -q tests/test_hindsight_service.py tests/test_semantic.py \
  tests/test_semantic_entrypoints.py tests/test_baton_rerank_batches.py
```

离线测试不需要第三方服务依赖；真实服务验证应使用新的临时 BATON root 和合成项目，完成后 `semantic clear` 删除本次自有 bank，停止自有服务。不要把测试指向真实全局 workbench 或未授权项目，也不要删除未知 listener 或其他 bank。
