# nattrak-proxy-docker

一个带 **token 鉴权**和**小时级缓存**的航路数据代理。把两个上游数据源归一化成一个 JSON 接口,对外域名为 `https://nattrak.cnrpg.top`,避免下游频繁请求上游。容器自身监听 `1674` 端口(HTTP),HTTPS 由前置反向代理终止后转发到该端口。

下游怎么把这些航路画到地图上(航路点解码、180° 日界线拆段、方向与时间状态),见 [§3 跨洋航线显示](#3-跨洋航线显示)。

---

## 1. 数据源

| 区域 | `region` | 主数据源 | 说明 |
| --- | --- | --- | --- |
| 大西洋 NAT | `NAT` | `https://nms.aim.faa.gov/datanat/nat.json` | FAA 官方 NAT Track NOTAM。按 `origin_id + start_datetime + end_datetime + notam_number_formatted` 把同一份消息的 `part_no` 分片合并后解析 |
| 太平洋 PAC | `PAC` | `https://api.flycharts.app/track` 中 `type=P` 的记录 | 保留上游返回的航路点、时间和高度字段 |

**NAT 合并**:FAA 只返回当前生效的航路(例如 UTC 12:10 时只有西向 A/B/C,东向 S–Z 的 01:00–08:00Z 窗口已过)。因此 FAA 成功后,还会再取一次 flycharts 中 `valid_from` 属于**当前 UTC 日期**的 `type=N` 记录,按 `(code, direction)` 去重合并——FAA 已有的条目保留其 `origin` / `notam` / `tmi` / `nar` 等字段,缺失的时段由 flycharts 补齐(带 `via: "flycharts"`)。这样每天东西向两套 NAT 都会输出。

**优先级(不可颠倒)**:FAA 主源 > 本地当日缓存 / flycharts 当日补充(仅补 FAA 没有的条目) > flycharts 全量兜底(仅在 FAA 失败、异常或 0 条时启用)。同 `(code, direction)` 的条目一旦 FAA 有数据,一律采用 FAA 的字段,其他源不得覆盖。

**本地当日缓存**:代理会把当日 UTC 的 NAT 航路写入 `NAT_CACHE_FILE`(默认 `/app/data/nat_cache.json`)。之后即使 FAA 已清掉东向、flycharts 也暂时取不到,缓存里的 S–Z 仍会合并进输出;容器重建/重启后从文件恢复。缓存只保留今天和昨天,跨 UTC 日自动淘汰,不会长期堆积历史数据。

**NAT 兜底**:FAA 接口有 WAF,会间歇性返回 403。采集器带浏览器请求头和 4 次重试(间隔 2 秒);只要 FAA 请求失败、数据格式异常或解析出 0 条航路,就**全量改用 flycharts 的 `type=N` 记录**,不做时段过滤,并在 `sources.atlantic` 中标记 `fallback: true` 和 `note`。兜底数据形状与 FAA 一致,但只有兜底路径下会出现 `via: "flycharts"` 字段。

**注意**:PAC 侧保留上游返回的**全部 `type=P` 记录**,NAT 正常路径保留**当日 UTC 全部 NAT**(东西向两套),NAT 兜底侧保留 flycharts 的**全部 `type=N` 记录**(含历史日期)。下游应按 `valid_from` / `valid_to` 过滤出当前生效的航路。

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
      "note": "FAA feed unavailable; using all flycharts type=N tracks"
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
| `name` | string / null | 航路名称,如 `TRACK1`;FAA 主源实测为 `null`,显示时用 `NAT ${code}` 兜底 |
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

## 3. 跨洋航线显示

`route` 是**混合格式的航路点字符串**,不是经纬度,直接交给地图库会画错。正确顺序是:解码每个航路点 → 按 180° 日界线拆段 → 再叠加方向、高度与时间状态。

### 3.1 航路点解码

| 形式 | 实例 | 含义 | 解码为 |
| --- | --- | --- | --- |
| 五字码 | `JOOPY`、`DOGAL`、`CURVS` | 命名航路点 | 查航路点库,查不到则断开 |
| 纬度/经度 | `49/50` | 49°N 50°W | `49, -50` |
| 度分/经度 | `4830/50`、`6130/40` | 48°30′N 50°W | `48.5, -50` |
| 显式经纬 | `52N160W`、`35N150E` | 52°N 160°W | `52, -160` |
| 日界线点 | `29N180E`、`44N180E` | 180° 经线 | `29, 180` |

- `dd/DDD` 与 `ddmm/DDD` 只出现在 NAT,**一律北纬、西经**:`DDD` 是西经度数,4 位时后两位是分(除以 60)。
- `ddNdddW` / `ddNdddE` 只出现在 PAC,半球由字母决定;`180E` 与 `180W` 都落在同一条经线上,按 `±180` 处理即可。
- 五字码必须查航路点库(NAT 的 `DOGAL`、`BEXET`,`PAC` 的 `CURVS`、`RIZON` 都是坐标外的命名点)。**查不到时丢弃该点并在处切断折线**,不要跳过它连下一个点,否则会拉出一条横穿大陆的直线。

```js
// 返回 {lat, lon},五字码且无航路点库时返回 null
function decodeFix(token, fixes) {
  const t = token.trim().toUpperCase();
  if (/^\d{2}(\d{2})?\/\d{2,3}$/.test(t)) {
    const [latPart, lonPart] = t.split('/');
    const lat = latPart.length === 4
      ? Number(latPart.slice(0, 2)) + Number(latPart.slice(2)) / 60
      : Number(latPart);
    return { lat, lon: -Number(lonPart) };          // NAT:北纬 + 西经
  }
  const m = /^(\d{2})N(\d{1,3})([EW])$/.exec(t);
  if (m) return { lat: Number(m[1]), lon: Number(m[2]) * (m[3] === 'W' ? -1 : 1) };
  return fixes[t] || null;
}
```

### 3.2 180° 日界线拆段

PAC 航路几乎条条跨日界线,例如 `TRACK2` 的 `49N180E → 49N170W`。若把这两个点原样交给地图库,它会按经度数值连线,从 +180 一路画到 -170 —— 横贯整张图的一条长线,中间是空的(与安卓/iOS 端此前修的航路绕圈问题同源)。

处理方式:相邻两点经度差超过 180° 时视为穿过日界线,在 ±180 处补一个插值点,前一段收在 180、后一段从 -180 起,各画一条线。

```js
function splitAtAntimeridian(points) {
  if (points.length < 2) return points.length ? [points] : [];
  const out = [];
  let seg = [points[0]];
  for (let i = 1; i < points.length; i++) {
    const a = seg[seg.length - 1], b = points[i];
    const delta = b.lon - a.lon;
    if (Math.abs(delta) > 180) {
      const edge = delta < 0 ? 180 : -180;          // 向东穿 180、向西穿 -180
      const span = delta < 0 ? delta + 360 : delta - 360;
      const k = Math.abs(span) < 1e-9 ? 0.5 : (edge - a.lon) / span;
      const lat = a.lat + (b.lat - a.lat) * Math.min(1, Math.max(0, k));
      // 端点本身已落在日界线上时不要重复补点
      out.push(a.lon === edge ? seg : [...seg, { lat, lon: edge }]);
      seg = b.lon === -edge ? [b] : [{ lat, lon: -edge }, b];
    } else {
      seg.push(b);
    }
  }
  if (seg.length >= 2) out.push(seg);
  return out;
}
```

### 3.3 时间状态

| 来源 | `tracks[]` 覆盖范围 |
| --- | --- |
| NAT(FAA 主源 + 当日 flycharts 补充) | **当日 UTC 全部 NAT**(当前有效 + 同日其它时段,如东向 S–Z 与西向 A/B/C) |
| NAT(兜底 flycharts) | **全部 `type=N` 记录,含未生效与已过期** |
| PAC | **全部 `type=P` 记录,含未生效与已过期** |

NAT 正常路径会包含同一 UTC 日期的两套航路:例如西向 A/B/C(`11:30–19:00Z`)和东向 S–Z(`01:00–08:00Z`),后者在时间上已过期但仍属当日发布。PAC 响应里还出现过 `valid_from: 2026-11-25` 的过期 `TRACK12`,和 21:00Z 才生效的 `TRACKA`。显示前按 `valid_from <= now <= valid_to` 过滤;若想保留全量做列表,把过期项画成虚线或降到 30% 不透明度,别让它和现行航路同样醒目。

### 3.4 名称与方向

- FAA 主源的 `name` 实测为 `null`(本例 11 条 NAT 全部如此),标牌与列表用 `NAT ${code}` 兜底;PAC 的 `name` 是 `TRACK1` 这类完整名称。
- `direction` 为 `E` / `W` 时画单向箭头(放在折线中点或末端,沿切线方向);为 `null` 表示 FAA 给出了互相冲突的高度、方向不明,画无箭头线并标 `B`。

### 3.5 高度

`levels` 单位是**百英尺**,`340` 即 `FL340`。按当前方向取 `east_levels` 或 `west_levels` 即可,两者互为另一方向的可用高度。PAC 上游 `altitudes` 目前是空数组,`levels` 也是 `[]`,此时不要渲染高度行,别显示成 `FL0`。

### 3.6 衔接航路

`nar`(北美侧)与 `eur_routes`(欧洲侧)只在 FAA 主源有值,如 `["N371B", "N359C"]`。它们是**另一条航路**,与主航路不共享航路点,应画在航线两端外侧,用虚线 + 小字号标注,不要并入主折线。

### 3.7 建议样式

| 元素 | 建议 |
| --- | --- |
| NAT 航路 | 实线,2px,冷色 |
| PAC 航路 | 实线,2px,暖色,与 NAT 区分 |
| 过期 / 未生效 | 同色虚线,不透明度 60~70%(别只靠降透明度,见 3.8) |
| 航路标牌 | `NAT S` / `TRACK1`,置于折线中点,反色描边保证深色底图可读 |
| 方向 | 箭头沿切线,浮在线上方 6px |
| 高度 | 仅在选中或悬停时显示 `FL340-390` |

### 3.8 日夜模式

底图在两套配色下亮度差极大(浅色路网底图 / 深色夜间底图 / 卫星影像),同一套颜色在一侧很容易糊掉。四条规则:

**1. 压在固定底色上的元素,不要用随系统主题反色的语义色。**
典型错误:白色玻璃卡片上的图标用"主文字色",深色模式下它变成近白,压在白色卡片上等于没画。这类元素要固定前景色 —— 白卡深字、深卡浅字,与底图主题解耦。

**2. 航路线准备两套,按底图明暗切换,而不是只调透明度。**

| 元素 | 浅色底图 | 深色底图 |
| --- | --- | --- |
| NAT 航路 | `#1D4ED8`(深蓝) | `#8CB4F5`(浅蓝) |
| PAC 航路 | `#8A5A00`(深琥珀) | `#E0B45C`(浅琥珀) |
| 过期 / 未生效 | 虚线 `#7B7B84` | 虚线 `#9AA4B2` |
| 航路文字 | `#17171B` + 白色 halo 1.2 | `#F3F0E9` + 黑色 halo 1.2 |
| 标牌 | 白玻璃 + 深字 | 深玻璃 + 浅字,另加 1px 30% 白描边 |

上表这组色对各自底色的对比度实测都在 4:1 以上(浅底 6.7 / 5.9 / 4.2,深底 9.1 / 9.9 / 7.6),高于线要素 3:1 的下限。

**3. 不要只靠降低不透明度区分状态。**30% 的线在深色底图上几乎消失;过期航路请用虚线 + 保留 60~70% 不透明度,亮度差异交给虚线表达。

**4. 按"底图该处明暗"切换,不是按系统主题。**卫星影像、以及晨昏线的夜侧,在浅色主题下同样是深色底图。判断依据应是当前底图样式 + 该航路所在区域的底色,而不是 `prefers-color-scheme`。深色底图上的深色卡片如果没有描边,轮廓会完全融进背景 —— 这是实践中最容易漏的一处。

> 航路本身是航路点折线,不必做大圆插值;但若要在球体投影上渲染,拆段后的端点仍落在 ±180,球面接缝处两条线自然衔接。

---

## 4. 刷新机制

- 容器启动时立即采集一次,保证服务起来就有数据。
- 调度线程每 20 秒检查一次,在 `FETCH_MINUTE`(默认 `0`,即每小时整点)触发刷新;刷新成功后该小时不再重复。
- 两个数据源独立采集:一个失败不影响另一个;单个源失败时每 `RETRY_INTERVAL`(默认 60 秒)重试,并**保留上一次成功的缓存**。
- NAT 在 FAA 成功后会额外取一次 flycharts 当日 `type=N` 并合并去重;FAA 解析出 0 条航路视为源失败,立即切到 flycharts 全量 NAT;只有两个源都拿不到数据时才不会更新缓存,`sources.*.error` 会记录失败原因。

---

## 5. 部署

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
├── mounts/00_app/data/app.py
└── mounts/01_data/data/.gitkeep
```

`mounts/01_data/data` 映射到容器的 `/app/data`,用于持久化 NAT 当日缓存 `nat_cache.json`;升级时保留这个目录即可留住已发布的东向航路。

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
| `NAT_CACHE_FILE` | `/app/data/nat_cache.json` | NAT 当日缓存文件,需放在可写且持久化的目录 |
| `TZ` | `Asia/Shanghai` | 时区 |

改了环境变量后,如果用 1Panel 导入包部署,需要同步修改 `make_1panel_backup.py` 里的 `env` 并重新运行该脚本生成备份包。

---

## 6. 文件说明

| 文件 | 用途 |
| --- | --- |
| `app.py` | 采集、解析、缓存与 HTTP 服务,纯 Python 标准库实现 |
| `Dockerfile` | `python:3.13-alpine` 镜像 |
| `docker-compose.yml` | Compose 部署配置 |
| `make_1panel_backup.py` | 生成 1Panel 容器导入备份包 |
| `nattrak-proxy-docker-20261209.tar.gz` | 已生成的 1Panel 导入包 |
