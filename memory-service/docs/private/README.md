# 私有记录目录

本目录存放**不适合公开**的个人授权、维护窗口与验收档案，例如 M6 正式迁移期间的授权记录、窗口执行记录、预检证据与冻结哈希清单。

公开仓库只保留本说明文件。实际正文不进入仓库工作树，归档在外部私有记录包中：

- 归档包：`/Volumes/External/memory-service-m6-backup/merge-prep-20261217-010654/memory-service-private-records.tar.gz`
- 备份根目录：`/Volumes/External/memory-service-m6-backup/`
- 包内路径：`docs/private/` 下同名子目录与文件

## 为什么单独放置

这些文件的性质与产品代码不同：它们记录的是特定个人在特定时间、特定机器上做出的授权决定，包含姓名、主机名、私有项目路径等身份信息。把它们与公开的产品代码放在一起，会让仓库历史带上与项目本身无关的个人数据。

## 目录结构

| 路径 | 内容 |
| --- | --- |
| `docs/private/m6-formal-migration/` | M6 正式迁移的授权、预检、窗口执行与复核记录 |
| `docs/private/runbooks/` | M6 期间的本机部署与只读复核手册 |
| `docs/private/M6-*.json` | M6 预检证据与冻结哈希清单 |

## 与产品代码的关系

产品代码（`service/`、`clients/`、`contracts/`、`adapters/`、`workers/`、`migration/`）、通用设计文档（`docs/architecture/`、`docs/milestones/00`–`05b`）、评测与测试都不在此目录，可以正常公开。它们不依赖本目录中的任何文件。
