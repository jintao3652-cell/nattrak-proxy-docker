# nattrak-proxy-docker

一个带 **token 鉴权**和**小时级缓存**的航路数据代理。把两个上游数据源归一化成一个 JSON 接口,对外域名为 `https://nattrak.cnrpg.top`,避免下游频繁请求上游。容器自身监听 `1674` 端口(HTTP),HTTPS 由前置反向代理终止后转发到该端口。

---

## 1. 数据源

| 区域 | `region` | 主数据源 | 说明 |
| --- | --- | --- | --- |
| 大西洋 NAT | `NAT` | `https://nms.aim.faa.gov/datanat/nat.json` | FAA 官方 NAT Track NOTAM。按 `origin_id + start_datetime + end_datetime + notam_number_formatted` 把同一份消息的 `part_no` 分片合并后解析 |
| 太平洋 PAC | `PAC` | `https://api.flycharts.app/track` 中 `type=P` 的记录 | 保留上游返回的航路点、时间和高度字段 |

**NAT 兜底**:FAA 接口有 WAF,会间歇性返回 403。采集器带浏览器请求头和 4 次重试(间隔 2 秒);全部失败时自动改用 flycharts 的 `type=N` 记录(只保留当前有效时段的数据),并在 `sources.atlantic` 中标记 `fallback: true` 和 `note`。兜底数据与 FAA 数据形状一致,但只有兜底路径下会出现 `via: "flycharts"` 字段。

**注意**:PAC 侧目前**保留上游返回的全部 `type=P` 记录**,包括尚未生效或已过期的;下游应根据 `valid_from` / `valid_to` 自行过滤。NAT 主源(FAA)由上游保证只返回当前生效的航路;NAT 兜底侧仅返回当前时段的记录。

---

## 2. 数据接口

### 请求

```http
GET https://nattrak.cnrpg.top/<任意路径>?token=admin123456
```

- 路径不限:`/`、`/api/tracks`、`/track` 等都返回同一份缓存
- 域名已启用 HTTPS;前置反向代理把 443 的请求转发到容器的 `1674` 端口。若直连服务器,可用 `http://<服务器IP>:1674/...`
- `HEAD` 请求行为与 `GET` 相同,但不返回 body
- `POST` 返回 `405`

### 鉴权

以下三种方式任选其一,令牌默认为 `admin123456`:

| 方式 | 示例 |
| --- | --- |
| Query 参数 | `?token=admin123456` |
| 请求头 | `X-Token: admin123456` |
| Bearer | `Authorization: Bearer admin123456` |

无 token 或 token 错误返回 `401`;缓存尚未准备好返回 `503`;成功返回 `200`。

### 响应头

| Header | 说明 |
| --- | --- |
| `Content-Type` | `application/json; charset=utf-8` |
| `X-Upstream-Fetched-At` | 最近一次成功采集的时间(ISO 8601,本地时区) |
| `X-Cache` | 恒为 `HIT` |
| `Cache-Control` | `no-store` |

### 响应体结构

```json
{
  "updated_at": "2026-12-09T13:31:39+08:00",
  "sources": {
    "pacific": {
      "url": "https://api.flycharts.app/track",
      "fetched_at": "2026-12-09T13:31:28+08:00",
      "count": 13
    },
    "atlantic": {
      "url": "https://nms.aim.faa.gov/datanat/nat.json",
      "fetched_at": "2026-12-09T13:31:34+08:00",
      "count": 11,
      "fallback": true,
      "note": "FAA feed unavailable; using flycharts type=N fallback"
    }
  },
  "tracks": [ ... ]
}
```

**顶层字段**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `updated_at` | string | 本次响应生成时间 |
| `sources` | object | 两个数据源的采集状态,键为 `pacific` / `atlantic` |
| `sources.*.url` | string | 实际使用的上游地址;NAT 走兜底时会变成 flycharts 地址 |
| `sources.*.fetched_at` | string / null | 最近一次成功采集时间 |
| `sources.*.count` | number | 该源的航路条数 |
| `sources.*.error` | string | 仅采集失败时存在 |
| `sources.*.fallback` | boolean | 仅 NAT 走兜底时为 `true` |
| `sources.*.note` | string | 仅走兜底时存在,说明原因 |
| `tracks` | array | 归一化后的航路列表,NAT 在前、PAC 在后,按方向和字母排序 |

**`tracks[]` 字段**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `region` | string | `NAT` 或 `PAC` |
| `code` | string | 航路字母/编号,如 `S`、`A`、`1` |
| `name` | string | 航路名称,如 `NATS`、`TRACK1` |
| `direction` | string / null | `E` 东向、`W` 西向、`B` 双向;FAA 中高度互相冲突时为 `null` |
| `route` | string[] | 航路点序列。五字码(`JOOPY`)或坐标(`49/50` = 49°N 50°W,`4830/50` = 48°30′N 50°W,`52N160W`) |
| `levels` | number[] | 可用高度,单位为**百英尺**(340 = FL340)。NAT 取 `east_levels` 或 `west_levels` 的非空值;PAC 上游 `altitudes` 当前为空数组 |
| `east_levels` | number[] | 东向可用高度;该方向不可用时为 `[]` |
| `west_levels` | number[] | 西向可用高度;该方向不可用时为 `[]` |
| `nar` | string[] | 北美侧衔接航路,如 `N371B` |
| `eur_routes` | string[] | 欧洲侧衔接航路,`NIL` 已剔除 |
| `valid_from` / `valid_to` | string | UTC 有效时间 |
| `origin` | string | **仅 FAA 源**:发布单位,如 `CZQXZQZX` |
| `notam` | string | **仅 FAA 源**:NOTAM 编号,如 `CZQX1209/26` |
| `tmi` | number | **仅 FAA 源**:Track Message Identifier,如 `343` |
| `via` | string | **仅 NAT 兜底路径**:恒为 `flycharts` |

### 示例

```bash
curl 'https://nattrak.cnrpg.top/api/tracks?token=admin123456'
```

NAT(FAA 路径):

```json
{
  "code": "S", "name": "NATS", "region": "NAT", "direction": "E",
  "route": ["JOOPY", "49/50", "52/40", "53/30", "54/20", "DOGAL", "BEXET"],
  "east_levels": [340, 350, 360, 370, 380, 390, 400], "west_levels": [],
  "levels": [340, 350, 360, 370, 380, 390, 400],
  "nar": ["N371B", "N359C"], "eur_routes": [],
  "valid_from": "2026-12-09T01:00:00Z", "valid_to": "2026-12-09T08:00:00Z",
  "origin": "CZQXZQZX", "notam": "CZQX1209/26", "tmi": 343
}
```

PAC:

```json
{
  "code": "1", "name": "TRACK1", "region": "PAC", "direction": "E",
  "route": ["CURVS", "RIZON", "52N160W", "51N150W", "50N140W"],
  "levels": [], "east_levels": [], "west_levels": [],
  "nar": [], "eur_routes": [],
  "valid_from": "2026-12-09T07:00:00.000Z", "valid_to": "2026-12-09T21:00:00.000Z"
}
```

---

## 3. 刷新机制

- 容器启动时立即采集一次,保证服务起来就有数据。
- 调度线程每 20 秒检查一次,在 `FETCH_MINUTE`(默认 `0`,即每小时整点)触发刷新;刷新成功后该小时不再重复。
- 两个数据源独立采集:一个失败不影响另一个;单个源失败时每 `RETRY_INTERVAL`(默认 60 秒)重试,并**保留上一次成功的缓存**。
- 只有两个源全部失败时才不会更新缓存;`sources.*.error` 会记录失败原因。

---

## 4. 部署

### Docker Compose

```bash
docker compose up -d --build
curl 'https://nattrak.cnrpg.top/?token=admin123456'
```

### 1Panel 导入容器备份包

仓库根目录下的 `nattrak-proxy-docker-20261209.tar.gz` 是按 1Panel 容器备份格式生成的导入包:

```
nattrak-proxy-docker-20261209/
├── inspect.json
├── meta.json
├── network.json
└── mounts/00_app/data/app.py
```

- **不要改文件名**:1Panel 依赖顶层目录名与文件名(去掉 `.tar.gz`)一致。
- 导入前删除上次残留的同名容器 `nattrak-proxy-docker`。
- 目标机器需要 `python:3.13-alpine` 镜像;离线环境请先 `docker pull python:3.13-alpine && docker save python:3.13-alpine -o python.tar`,在目标机 `docker load -i python.tar`。

### 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `FLYCHARTS_URL` / `UPSTREAM_URL` | `https://api.flycharts.app/track` | flycharts 上游;`UPSTREAM_URL` 为旧名兼容 |
| `FAA_NAT_URL` | `https://nms.aim.faa.gov/datanat/nat.json` | FAA NAT 上游 |
| `ACCESS_TOKEN` | `admin123456` | 访问令牌 |
| `PORT` | `1674` | 监听端口 |
| `FETCH_MINUTE` | `0` | 每小时第几分钟刷新 |
| `RETRY_INTERVAL` | `60` | 失败重试间隔(秒) |
| `FETCH_ATTEMPTS` | `4` | 单源最大尝试次数 |
| `FETCH_BACKOFF` | `2` | 尝试间隔(秒) |
| `TZ` | `Asia/Shanghai` | 时区 |

改了环境变量后,如果用 1Panel 导入包部署,需要同步修改 `make_1panel_backup.py` 里的 `env` 并重新运行该脚本生成备份包。

---

## 5. 文件说明

| 文件 | 用途 |
| --- | --- |
| `app.py` | 采集、解析、缓存与 HTTP 服务,纯 Python 标准库实现 |
| `Dockerfile` | `python:3.13-alpine` 镜像 |
| `docker-compose.yml` | Compose 部署配置 |
| `make_1panel_backup.py` | 生成 1Panel 容器导入备份包 |
| `nattrak-proxy-docker-20261209.tar.gz` | 已生成的 1Panel 导入包 |
