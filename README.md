# astrbot_plugin_group_image_archive

AstrBot 群聊图片归档与去重插件（适配 AstrBot v4.30+）。自动监听并保存群消息中产生的图片（包括合并转发消息中的图片）到本地目录，按天自动创建子文件夹存图，支持群聊白名单/黑名单与多维度筛选，并通过两级去重算法避免重复保存。

## 功能特性

- **按天自动分子文件夹存图**：按配置时区（默认 `Asia/Shanghai`）每天自动创建 `YYYY-MM-DD` 子文件夹，支持三种目录结构：
  - `date`（默认）：`根目录/YYYY-MM-DD/`
  - `date_group`：`根目录/YYYY-MM-DD/群号/`
  - `group_date`：`根目录/群号/YYYY-MM-DD/`
- **群聊黑白名单与精细筛选**：
  - 独立维护 **白名单群号 (`whitelist_groups`)** 与 **黑名单群号 (`blacklist_groups`)**，通过 `group_filter_mode` 在 `all` / `whitelist` / `blacklist` 之间自由切换（黑名单在白名单模式下同样优先排除）。
  - 支持 **发送者黑名单 (`blacklist_senders`)**、**跳过动图 (`skip_animated`)**、**允许格式 (`allowed_formats`)**、**最小尺寸 (`min_width` / `min_height`)** 与 **文件大小区间** 过滤。
  - 支持直接通过聊天指令动态调整黑白名单并自动持久化到 AstrBot 插件配置。
- **两级去重体系**：
  1. **第一级：SHA-256 精确字节去重** — 完全相同的原图、群内直接转发图，`O(1)` SQLite 索引命中，零误判。
  2. **第二级：双感知哈希近似去重（64-bit dHash + 64-bit pHash）** — 针对 QQ/IM 群聊常见的二次压缩、保存重发、分辨率缩放、EXIF 旋转、PNG/JPG 互转等场景，结合宽高比误差与动图帧数校验，兼顾召回率与极低误判率。
  3. **多范围可选**：`global`（跨天跨群全局去重，默认）/ `daily`（仅当天去重）/ `per_group`（按群独立去重）。
  4. **缺失自愈**：当已索引图片被手动从磁盘删除时，再次收到相同图片会自动重新保存。
- **零重型第三方依赖**：仅依赖 Python 标准库与 AstrBot 已内置的 `Pillow`。

## 安装方式

1. 将本插件目录 `astrbot_plugin_group_image_archive` 复制到 AstrBot 的 `data/plugins/` 目录下（或打包为 `.zip` 在 WebUI 插件管理中上传安装）。
2. 重载插件或重启 AstrBot。
3. 在 AstrBot WebUI 的插件配置页中按需设置本地保存路径 `storage_dir`、群白名单/黑名单与其他筛选参数。

## 指令说明

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/imgarchive status`（`/存图 状态`） | 所有人 | 查看今日新增、累计已存、群筛选模式与去重命中统计 |
| `/imgarchive filter`（`/存图 筛选`） | 所有人 | 查看当前群过滤模式、白名单、黑名单及图片筛选规则 |
| `/imgarchive mode <all\|whitelist\|blacklist>`（`/存图 模式`） | 管理员 | 切换群聊过滤模式并持久化保存 |
| `/imgarchive allow [群号]`（`/存图 白名单添加`） | 管理员 | 添加指定群号（省略时为当前群）到白名单并保存 |
| `/imgarchive unallow [群号]`（`/存图 白名单移除`） | 管理员 | 从白名单移除指定群号（省略时为当前群）并保存 |
| `/imgarchive block [群号]`（`/存图 黑名单添加`） | 管理员 | 添加指定群号（省略时为当前群）到黑名单并保存 |
| `/imgarchive unblock [群号]`（`/存图 黑名单移除`） | 管理员 | 从黑名单移除指定群号（省略时为当前群）并保存 |
| `/imgarchive toggle`（`/存图 开关`） | 管理员 | 动态暂停/恢复群图片自动归档并保存 |
| `/imgarchive dedup [apply\|delete]`（`/存图 去重扫描`） | 管理员 | 扫描目录补建索引；默认预览，`apply` 移至 `_duplicates`，`delete` 删除 |

## 测试

```bash
pytest -q
```
