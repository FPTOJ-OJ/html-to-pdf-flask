# HTML to PDF Service (Flask + Playwright Chromium)

Microservice chuyển đổi nội dung HTML (kèm CSS, KaTeX/MathJax JS và ảnh/SVG tĩnh) sang PDF chuẩn A4, trả về chuỗi base64 qua HTTP JSON.

---

## 1. Cài đặt

### Tạo môi trường ảo & cài thư viện Python

```bash
python3 -m venv env
source env/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### Cài đặt trình duyệt Chromium cho Playwright

```bash
playwright install chromium
# Nếu thiếu thư viện hệ thống trên Ubuntu/Debian:
sudo env/bin/playwright install-deps chromium
```

---

## 2. Chạy dịch vụ

### Cách 1: Chạy trực tiếp (Development)

```bash
BASE_PATH=/home/kien/site env/bin/python main.py 127.0.0.1 8888
```

### Cách 2: Chạy Production với uWSGI & Supervisor

Cấu hình `/etc/supervisor/conf.d/html-to-pdf-flask.conf`:

```ini
[program:html-to-pdf-flask]
command=/home/kien/html-to-pdf-flask/env/bin/uwsgi --ini uwsgi.ini
directory=/home/kien/html-to-pdf-flask
stopsignal=TERM
stopasgroup=true
killasgroup=true
environment=BASE_PATH="/home/kien/site",PLAYWRIGHT_BROWSERS_PATH="/home/kien/.cache/ms-playwright",PDF_SCALE="0.75"
stdout_logfile=/home/kien/site/logs/html-to-pdf-flask_log.log
stderr_logfile=/home/kien/site/logs/html-to-pdf-flask.log
autorestart=true
```

Nạp lại Supervisor:

```bash
sudo supervisorctl reread
sudo supervisorctl update
sudo supervisorctl restart html-to-pdf-flask
```

**Lưu ý biến môi trường:**
- `BASE_PATH`: Thư mục gốc của FPTOJ Site (ví dụ `/home/kien/site`). Các đường dẫn tương đối như `/static/...`, `/userdata/...` sẽ được tự động ánh xạ sang `file://<BASE_PATH>/...` để Chromium nạp CSS/JS/font/SVG trực tiếp từ đĩa.
- `PLAYWRIGHT_BROWSERS_PATH`: Đường dẫn chứa trình duyệt Chromium của Playwright (rất cần thiết nếu Supervisor chạy dưới user khác user đã cài `playwright install chromium`).
- `PDF_SCALE`: Tỷ lệ thu phóng khi xuất PDF (`0.1` – `2.0`, mặc định `0.75` tức `75%`).
- `BROWSER_IDLE_SECS`: Tự tắt hẳn Chromium + Playwright driver khi không có request trong ngần này giây (mặc định `120`). Browser chỉ được bật lại ở request kế tiếp. Đặt `0` để luôn giữ browser nóng (không khuyến nghị vì tốn ~300 MB/worker).
- `BROWSER_MAX_AGE_SECS` / `BROWSER_MAX_REQUESTS`: Recycle browser sau tối đa ngần này giây / số request (mặc định `1800` / `100`).
- `MAX_CONCURRENT_RENDERS`: Số request render đồng thời tối đa mỗi worker trước khi trả `503` (mặc định `2`).

**Chạy dưới user không đặc quyền:** đặt `user=kien` (hoặc user riêng) trong file supervisor để Chromium không chạy bằng root. Khi đó user này cần đọc được `BASE_PATH`, `PLAYWRIGHT_BROWSERS_PATH` và ghi được file log (supervisor mở log hộ nên chỉ cần quyền đọc).

> **RAM:** mỗi worker chỉ bật browser khi cần. Khi rảnh quá `BROWSER_IDLE_SECS`, toàn bộ Chromium bị đóng nên dịch vụ gần như không chiếm RAM. Request đầu tiên sau thời gian rảnh sẽ chậm thêm ~0.5–1s để khởi động lại browser.

Kiểm tra sức khoẻ: `GET /healthz` trả JSON gồm `browser.running`, `browser.idle_secs`, `browser.last_recycle`, số request đã phục vụ...

---

## 3. Sử dụng API

Gửi `POST /` với `application/x-www-form-urlencoded`:

- `title` *(bắt buộc)*: Tiêu đề tài liệu.
- `html` *(bắt buộc)*: Toàn bộ mã HTML cần chuyển sang PDF.
- `footer-template` *(tùy chọn)*: Mẫu footer HTML (hỗ trợ `{page_number}` và `{total_pages}`).
- `wait-for-class` *(tùy chọn)*: Chờ phần tử có class CSS xuất hiện trước khi xuất PDF.
- `wait-for-duration-secs` *(tùy chọn)*: Timeout tối đa tính bằng giây (mặc định `15`).

**Ví dụ:**

```bash
curl -X POST http://127.0.0.1:8888/ \
  -d "title=Test" \
  --data-urlencode "html=<h1>Xin chào FPTOJ</h1>"
```

**Kết quả thành công:**

```json
{
  "success": true,
  "pdf": "<base64-encoded-pdf>"
}
```

**Kết quả lỗi:**

```json
{
  "success": false,
  "message": "Missing required parameters"
}
```
