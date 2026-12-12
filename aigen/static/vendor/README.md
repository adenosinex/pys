# 本地基础库（/static/vendor/）

按设计文档 v3 第 9 节约定，生成的页面严禁引用任何外部 HTTP/HTTPS CDN，仅允许引用同源本地基础库：

- `pico.min.css`：Pico.css v2.1.1 classless（可复用平台已自托管的文件）
- `chart.umd.min.js`：Chart.js UMD 构建（用于数据可视化小应用）

在部署服务器上执行：

```bash
bash scripts/fetch_vendors.sh
```

即可自动拉取上述两个文件到本目录（或直接从平台既有静态目录软链/复制 `pico.min.css`）。
