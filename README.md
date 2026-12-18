# 高分子模型评测看板

内网入口为 <http://10.26.15.53:18176/>。应用部署在 cpu75 的内网地址上。浏览器通过独立的模型目录或数据集目录进入题目列表和单题详情，可以按题号、题面、类别和判定筛选，也可以并排核对同题答卷。

开发和维护前，请先阅读[智能体维护指南](AGENTS.md)，了解五套题库的评分口径、原生字段以及题目页的交互约定。

## 智能体读取数据

智能体可从[接口目录](http://10.26.15.53:18176/api/v1)发现数据集、搜索题目、读取模型答卷与逐题评审，或查询模型在整套题库的成绩。接口和网页使用同一份快照。[字段说明与调用示例](docs/agent-api.md) · [机器可读的 OpenAPI 规范](openapi.json)

## 标准化评测结果 API

题目和评测结果采用 `bench-atlas.eval.v1` 格式。题目由 `question.dataset_id` 与 `question.question_id` 唯一标识，模型由 `model.model_id` 标识。`request` 保存输入模型的原始请求，`response` 保存原始回答和可选思维链，`judgment` 保存判定、分数及评判器元数据。上传者应提供稳定的 `idempotency_key`，重试同一键会返回原记录，不会重复写入。

读取标准化结果：

```text
GET /api/v1/evaluations?dataset=polyie&question=q-001&model=model-a
GET /api/v1/evaluations/{submission_id}
```

启用上传服务时使用独立写库和 Bearer 凭证。凭证通过环境变量注入，不写入仓库：

```bash
export BENCH_ATLAS_UPLOAD_TOKEN='生成的随机长令牌'
python3 server.py --port 18176 --write-db data/evaluations.sqlite
```

上传请求：

```text
POST /api/v1/evaluations
Authorization: Bearer <token>
Content-Type: application/json
```

写库是可选的。未配置 `--write-db` 的实例继续保持只读发布模式。启用写库后，上传的数据集、模型成绩、题目和逐题答卷会在读取时与发布快照合并，直接显示在首页、题目列表和题目详情中，无需重建或重新发布快照。完整字段契约见 [OpenAPI 规范](openapi.json)。已有旧快照可运行 `python3 migrate_standard.py release/board.sqlite` 补齐规范化表，新的快照会在 `data_bundle.py build` 或 `build.py` 时直接生成。

## 下载到本机预览

仓库附带可直接运行的 [SQLite 数据库](release/board.sqlite) 和按数据集整理的[构建输入](data/datasets/)。安装 Python 3.9 或更高版本即可预览。

```bash
git clone https://github.com/zleung9/bench-atlas.git
cd bench-atlas
python3 server.py --port 18176
```

在浏览器打开 <http://127.0.0.1:18176/>。新增题库、为已有题库录入新模型结果、重建快照及提交拉取请求的步骤见[学生贡献指南](CONTRIBUTING.md)。构建输入包含题库说明、题目、作者参考、按模型分开的答卷和汇总成绩。题图按内容摘要去重。各题库的来源与评测批次见[来源记录](data/provenance/)。

```bash
python3 data_bundle.py build   # 从仓库文件重建数据库
python3 data_bundle.py check   # 核对快照与所有构建输入
```

## 维护者从原始运行归档导入历史批次

原始材料位于 `hpc:/polymer-multi-modal/Benchmark/`。每项成绩保留来源批次，空字段保留为空。当前导入器读取四个冻结评测集的 20261120 归档及相应的 20261126 Gemini 续测，以及 PolyReal 汇总表和逐题判定。新增批次文件名或格式变更时，先更新对应导入器中的批次映射，再核对统计口径。已有来源追加字段时，也应确认到网页字段的映射。

以下命令从本目录执行。同步到新建目录可以防止旧版本文件混入新快照。

```bash
snapshot=$(mktemp -d "$PWD/source-refresh.XXXXXXXX")
rsync -a -e 'ssh -o BatchMode=yes -o UpdateHostKeys=no' hpc:/polymer-multi-modal/Benchmark/ "$snapshot/"
python3 build.py --source "$snapshot" --version '填写实际归档和续测日期'
```

构建会生成包含题面、参考答案、判分、答卷和已关联题图的单个 SQLite 文件。外键、唯一性与完整性检查通过后替换本机待发布快照。可以在本机启动预览，再核对首页和逐题页。

```bash
python3 server.py --port 18176
# 在另一个终端验证
python3 verify_release.py http://127.0.0.1:18176 --source "$snapshot"
```

## 发布

```bash
bash deploy/publish.sh
python3 verify_release.py http://10.26.15.53:18176 --source "$snapshot"
```

发布脚本通过已配置的 `CPU75` 登录别名连接，核对远端主机名和内网地址，再上传独立版本目录。正式校园入口统一为 `10.26.15.53:18176`，映射到 cpu75 的 `172.16.12.75:18176`。systemd 负责使用临时低权限账号启动同一个网页与标准 API 服务。发布脚本校验快照，切换版本后检查总表、标准评测接口、接口说明和接口契约。若启动检查失败，脚本恢复上一次服务配置与版本。

- 服务名为 `bench-atlas-preview.service`。用 `systemctl status bench-atlas-preview` 查看状态。
- 部署根目录为 `/opt/polymer-benchmark-board`，`current` 指向正在使用的版本。每次发布保留旧版，可将 `current` 指回已验证版本并重启该服务。
- 仅更新代码或网页时运行 `bash deploy/publish.sh --keep-live-snapshot`，复用线上快照和配套来源记录。上传评测继续保存在 `/var/lib/bench-atlas-preview/evaluations.sqlite`，上传凭证通过部署目录下权限受限的 `upload.env` 提供。
- 线上评测可持续上传并覆盖同题同模型的展示记录。上线后用 `node check_browser.mjs http://10.26.15.53:18176/ --navigation-only` 验收实时目录与题目导航，本地历史快照仍执行完整浏览器回归。
- 生产目录只包含网页、服务程序和发布快照。原始运行回执以及答题请求归档保存在数据源端。
