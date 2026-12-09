# Thiết kế tham khảo: nền tảng bán vé ở quy mô CTicket

[English](reference-design-cticket.md)

Tài liệu này thiết kế một nền tảng bán vé concert ở quy mô của CTicket, theo khung 5 bước của system design. EventHub cài đặt một phiên bản thu nhỏ của thiết kế này. Xem [README](../README.md) để biết EventHub thực sự xây những gì.

| Thiết kế này (quy mô CTicket) | EventHub |
| --- | --- |
| 4 service trên Kubernetes | Một app FastAPI chia module `catalog`, `queue`, `booking`, `ticketing` |
| Outbox đẩy sang Kafka | Worker đọc thẳng bảng outbox bằng `FOR UPDATE SKIP LOCKED` |
| Multi-AZ, Patroni, PgBouncer, CDN, WAF, DR theo region | Một VPS, Docker Compose, backup hằng ngày |
| Hàng đợi số thứ tự trên Redis | Giữ nguyên thiết kế, làm ở giai đoạn sau |
| REAL FAN, đợt mở bán, lọc theo vị trí | Ngoài phạm vi |
| Soát vé offline, nhiều cổng thanh toán | Ngoài phạm vi |
| 300k người đồng thời, 30k–60k RPS đọc | Từ 1.000 người dùng đồng thời, p95 dưới 500 ms, đo bằng k6 |

---

## 1. Bối cảnh: CTicket là gì?

CTicket.vn là nền tảng bán vé trực tuyến của Việt Nam, do Công ty Cổ phần Cresta vận hành, trụ sở tại Riverbank Place, TP.HCM. Thông cáo báo chí mô tả nền tảng này là "powered by Cake by VPBank". CTicket đã bán vé cho nhiều show lớn: tour G-Dragon 2025 ở Hà Nội, Daesung, Tempest, Kim Jae Joong, BIGBANG ở Mỹ Đình và fan meeting của T1. ([CTicket](https://cticket.vn/dispute-resolution-12Jun.pdf))

---

## 2. Yêu cầu chức năng

### 2.1 Các use case chính

- **Xem sự kiện, sơ đồ chỗ ngồi và hạng vé.** Với eSports, nền tảng có thêm các loại vé riêng: vé theo trận, vé theo ngày, vé theo vòng và vé cả giải, chia khu Team Zone và Fan Zone. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Vào phòng chờ và hàng đợi ảo lúc mở bán.** Khi mở bán, người dùng được đưa vào hàng đợi và nhận số thứ tự. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Xác thực người mua, chống bot.** Đây là điểm khác biệt chính của CTicket:
    - Tính năng REAL FAN dùng câu hỏi trắc nghiệm về nghệ sĩ thay cho CAPTCHA thông thường. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))
    - Bộ lọc theo vị trí địa lý chặn một số IP và kết nối VPN. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))
    - Bước xác thực nằm ngay trong luồng mua, không đợi đến lúc vé đã bị bán lại mới xử lý. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))
- **Chọn ghế, giữ chỗ và thanh toán.** Nền tảng quản lý ghế tập trung theo thời gian thực để tránh hai người đặt cùng một ghế. Người mua có thể trả bằng ví điện tử và QR, thẻ tín dụng hoặc thẻ quốc tế. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Nhận vé điện tử và check-in.** Vé được gửi qua email, và khán giả check-in bằng mã QR, có điều phối luồng người theo thời gian thực để tránh tắc ở cổng. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Use case cho ban tổ chức (BTC): cấu hình luật bán vé cho từng sự kiện.** BTC có thể xác minh fan của nghệ sĩ, nhận diện khách hàng thuộc hệ sinh thái đối tác, hoặc ưu tiên người mua theo khu vực. BTC cũng chia đợt bán. Ví dụ, show BIGBANG có 3 đợt: presale cho V.I.P Membership hết vé trong dưới 2 giờ, presale cho thẻ VPBank Mastercard hết trong dưới 4 giờ, và đợt bán chính thức hết trong khoảng 90 phút. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))

### 2.2 Ngoài phạm vi

Mình không thấy CTicket có chợ bán lại vé chính thức. Định hướng của họ là chặn phe vé ngay lúc mua. Vì vậy có thể loại các phần sau khỏi phạm vi:

- Chợ bán lại hoặc chuyển nhượng vé
- Định giá động
- Gợi ý sự kiện cá nhân hoá
- Phần cứng soát vé ở cổng
- Hoàn tiền phức tạp và giải quyết tranh chấp
- Công cụ tạo sự kiện chi tiết cho BTC

Nên giữ trọng tâm ở luồng **hàng đợi → xác thực → giữ ghế → thanh toán → phát vé**.

### 2.3 Người dùng và nền tảng

- **Người mua (fan):** chủ yếu ở Việt Nam. Ở show BIGBANG, gần 90% người mua thành công ở Việt Nam, số còn lại đến từ gần 20 quốc gia và vùng lãnh thổ khác. Nhóm fan eSports là Gen Z nên giao diện được thiết kế tối giản, ít bước nhất có thể. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html), [Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- **Ban tổ chức:** cấu hình đợt bán và luật bán.
- **Đối tác ngân hàng:** ví dụ VPBank và Cake, dùng cho các đợt presale theo thẻ.
- **Nhân viên soát vé:** làm việc tại địa điểm diễn.
- **Nền tảng:** web và app. Một chương trình ưu đãi của Cake áp dụng cho giao dịch mua vé trên CTicket qua app và website. ([Cake](https://cake.vn/uu-dai/doi-tac-uu-dai/cham-cake-2in1-san-ve-cticket-hoan-den-200k))

---

## 3. Yêu cầu phi chức năng

CTicket không công bố DAU, MAU hay RPS. Các con số dưới đây gồm số liệu đã được công bố và phần mình tự ước lượng theo kiểu back-of-envelope.

**Số liệu đã được công bố:**

- Fan meeting T1: hơn 300.000 người vào phòng chờ cùng lúc khi mở bán, mỗi lượt chọn vé và thanh toán mất trung bình khoảng 1 phút. ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))
- BIGBANG: hơn 150.000 người xếp hàng vào lúc cao điểm. ([VietNamNet](https://vietnamnet.vn/en/bigbang-hanoi-ticket-rush-puts-cticket-technology-to-the-test-2547749.html))
- Quy mô show: CTicket nói đã xử lý show tới 40.000 khán giả và cổng bán vé có thể tự động mở rộng (auto-scale). ([Znews](https://znews.vn/giai-phap-ve-cticket-mo-co-hoi-dua-viet-nam-thanh-diem-den-esports-post1610760.html))

| Câu hỏi | Ước lượng / đề xuất |
| --- | --- |
| **DAU/MAU** | Ngày thường: khoảng vài chục nghìn DAU, vài trăm nghìn MAU (ước lượng). Ngày mở bán show lớn: **150k–300k người dùng đồng thời** chỉ trong vài phút. Tải tăng đột biến, không đều. |
| **RPS** | 300k người trong phòng chờ, mỗi người hỏi trạng thái hàng đợi khoảng 5–10 giây một lần → **khoảng 30k–60k RPS đọc**, chưa tính tải trang và tài nguyên tĩnh. Phía sau hàng đợi: show 40k vé, khoảng 2 vé mỗi đơn → khoảng 20k đơn trong 1–2 giờ → **ghi chỉ khoảng 10–200 RPS** (giữ ghế, tạo đơn). |
| **Tỷ lệ đọc/ghi** | Lúc cao điểm rất lệch về đọc, khoảng **100:1 đến 1000:1** (xem sơ đồ ghế, hỏi trạng thái hàng đợi, xem tình trạng vé). Ghi ít nhưng cần **nhất quán mạnh** để không có hai người cùng giữ một ghế. |
| **Độ trễ** | Trang sự kiện và trạng thái hàng đợi: **dưới 100 ms**, phục vụ từ CDN hoặc cache. Giữ ghế và tạo đơn: **p99 khoảng 200 ms**, vì đúng quan trọng hơn nhanh. Thanh toán phụ thuộc cổng thanh toán (vài giây), nên chạy bất đồng bộ và có timeout để giải phóng ghế. |
| **Thời gian ngừng hoạt động chấp nhận được** | Trong khung mở bán: **gần như 0**, mục tiêu ≥ 99,99%, vì vài phút sập cũng gây khủng hoảng truyền thông. Ngoài giờ mở bán: 99,9% là đủ. Lịch mở bán biết trước nên có thể bảo trì vào thời điểm khác và mở rộng hạ tầng trước. Khi có sự cố, ưu tiên **nhất quán (CP)** cho kho vé và **sẵn sàng (AP)** cho phần duyệt sự kiện. |

**Bảo mật thanh toán:** CTicket không tự lưu thông tin thẻ, chỉ giữ token đã mã hoá do đối tác cổng thanh toán cấp. Với thẻ nội địa, họ chỉ lưu mã đơn hàng, mã giao dịch và tên ngân hàng. Vì vậy hệ thống có thể nằm ngoài phần lớn phạm vi PCI-DSS. ([CTicket](https://cticket.vn/payment-privacy_sep25.pdf))

Lưu ý: phần lớn số liệu ở trên lấy từ thông cáo báo chí và bài PR của CTicket, chưa được kiểm chứng độc lập. Riêng DAU/MAU, RPS và độ trễ là con số mình tự ước lượng.

---

## 4. Dữ liệu cốt lõi và API

PostgreSQL làm database chính và Redis làm cache là lựa chọn hợp lý. Có một điểm cần chỉnh: Redis không chỉ dùng để cache mà còn chạy hàng đợi ảo, rate limiting và đếm tồn kho nhanh. Nguồn sự thật (source of truth) cho vé và ghế vẫn phải là PostgreSQL.

### 4.1 Chọn database

**Vì sao PostgreSQL hợp làm DB chính**

- **Nghiệp vụ cần ACID.** Ghế, đơn hàng, thanh toán và vé phải nhất quán tuyệt đối, vì bán trùng một ghế là sự cố nghiêm trọng. Postgres có transaction, ràng buộc `UNIQUE`, khóa dòng và lệnh `UPDATE ... WHERE status = 'AVAILABLE'` chạy nguyên tử.
- **Lượng ghi nhỏ.** Theo ước lượng ở bước trước, ghi chỉ khoảng 10–200 RPS vì hàng đợi đã giới hạn số người được vào mua cùng lúc. Một primary Postgres xử lý được hàng nghìn transaction mỗi giây, nên không cần một DB phân tán chịu ghi lớn.
- **Dữ liệu có quan hệ rõ.** Event → show → khu → ghế → đơn → vé. BTC cũng cần báo cáo (doanh thu, số người đã check-in), mà SQL làm việc này dễ.
- **`JSONB` lưu được luật bán linh hoạt cho từng sự kiện** (REAL FAN, BIN thẻ ngân hàng, giới hạn theo khu vực) mà không phải đổi schema mỗi lần.
- **Partial index và partitioning** giúp truy vấn nhanh trên bảng ghế và vé khi dữ liệu lớn dần.

**Redis đảm nhiệm 4 việc**

| Vai trò | Cách làm |
| --- | --- |
| Hàng đợi ảo | `INCR queue:{show}:seq` cấp số thứ tự khi người dùng vào hàng. Admission worker tăng `queue:{show}:serving` theo nhịp hệ thống chịu được. Người vào trước giờ mở bán được gom vào một set, đến giờ mở bán thì xáo trộn ngẫu nhiên rồi mới cấp số. |
| Cache phần đọc | Trang sự kiện, sơ đồ ghế, tình trạng còn vé (bitmap hoặc hash theo khu). Chịu 30k–60k RPS đọc thay cho Postgres. |
| Rate limiting và chống bot | Token bucket theo user, IP và thiết bị. Đếm số lần trả lời REAL FAN sai. |
| Bộ đếm sơ bộ cho vé không đánh số ghế (GA) | `DECRBY` để loại sớm các yêu cầu khi đã hết vé. Sau đó Postgres vẫn xác nhận lại. |

**Nguyên tắc an toàn:** nếu Redis mất dữ liệu, hệ thống chỉ bị ảnh hưởng trải nghiệm (người dùng mất vị trí trong hàng đợi, cache phải tải lại) chứ không bị bán trùng vé. Mọi bước giữ ghế và chốt đơn đều phải qua Postgres.

**Các phương án khác đã cân nhắc**

| Phương án | Vì sao không chọn |
| --- | --- |
| MySQL | Gần như tương đương, MySQL 8 cũng có `SKIP LOCKED`. Chọn Postgres vì có `JSONB`, partial index và constraint mạnh hơn. Đây là lựa chọn ngang nhau, không có bên nào sai. |
| DynamoDB hoặc Cassandra | Chịu ghi rất lớn, nhưng nhu cầu ghi ở đây nhỏ. Transaction nhiều dòng (giữ ghế + tạo đơn) và báo cáo phức tạp hơn nhiều. Cassandra không có nhất quán mạnh mặc định. |
| CockroachDB hoặc Spanner | Hợp với SQL phân tán đa vùng. Người dùng gần 90% ở Việt Nam nên không cần, lại tốn thêm độ trễ ghi và chi phí. |
| MongoDB | Dữ liệu có quan hệ chặt và cần transaction, nên không có lợi thế. |

**Các trade-off cần nói rõ khi trình bày**

- Một primary Postgres là điểm nghẽn ghi duy nhất. Chấp nhận được vì hàng đợi đã giới hạn tải. Cần HA Multi-AZ (Patroni hoặc RDS Multi-AZ) để đạt mục tiêu downtime gần 0 trong lúc mở bán.
- **Connection pooling (PgBouncer) là bắt buộc**, vì mỗi connection Postgres tốn tài nguyên. Hàng đợi cũng giúp giữ số kết nối đồng thời ở mức hợp lý.
- Read replica phục vụ phần duyệt sự kiện chấp nhận độ trễ đồng bộ (replication lag). Riêng màn hình thanh toán và trạng thái vé của chính người dùng phải đọc từ primary.
- Vé GA có một dòng đếm tồn kho bị nhiều request tranh nhau (hot row). Có hai cách xử lý: chia bộ đếm thành N dòng (bucket), hoặc dùng Redis để loại sớm rồi Postgres chốt.

Các thành phần phụ đi kèm: Kafka hoặc SQS để phát vé, gửi email và xử lý webhook bất đồng bộ; S3 lưu ảnh và PDF vé.

### 4.2 Data model

```text
users             (id PK, phone UNIQUE, email UNIQUE, country, created_at)
organizers        (id PK, name)
venues            (id PK, name, city)
seats             (id PK, venue_id FK, section, row, number)   -- sơ đồ ghế cố định của địa điểm
events            (id PK, organizer_id FK, title, status, starts_at)
shows             (id PK, event_id FK, venue_id FK, starts_at) -- một event có nhiều đêm diễn
ticket_categories (id PK, show_id FK, name, price, is_seated, total_qty)
sale_phases       (id PK, show_id FK, name, starts_at, ends_at,
                   max_per_user, rules JSONB)                  -- membership, BIN thẻ, geo, REAL FAN
show_seats        (show_id FK, seat_id FK, category_id FK,
                   status,                                     -- AVAILABLE | HELD | SOLD
                   hold_id FK NULL,                            -- hạn giữ nằm ở holds.expires_at
                   PRIMARY KEY (show_id, seat_id))
holds             (id PK, user_id FK, show_id FK, phase_id FK, qty, expires_at,
                   status)                                     -- HELD | PAYING | CONFIRMED | EXPIRED | RELEASED
hold_seats        (hold_id FK, show_id, seat_id,
                   PRIMARY KEY (hold_id, seat_id))             -- các ghế hold đã yêu cầu, không bao giờ đổi
orders            (id PK, user_id FK, show_id FK, hold_id FK UNIQUE,
                   status, total, idempotency_key UNIQUE, created_at)
payments          (id PK, order_id FK, gateway, gateway_txn_id UNIQUE,
                   status, amount, created_at)                 -- chỉ lưu token và mã giao dịch, không lưu số thẻ
tickets           (id PK, order_id FK, show_id FK, seat_id FK NULL, category_id FK,
                   qr_code UNIQUE, checked_in_at NULL,
                   UNIQUE (show_id, seat_id))                  -- chặn bán trùng ở tầng DB
```

Ghi chú: `UNIQUE (show_id, seat_id)` trên `tickets` vẫn cho phép nhiều vé GA có `seat_id = NULL`, vì PostgreSQL mặc định coi các giá trị NULL là khác nhau. Đây là chủ ý: vé GA không có ghế nên không chặn trùng ở đây. Tồn kho GA do bộ đếm kiểm soát.

`hold_seats` ghi lại mỗi hold đã yêu cầu những ghế nào. `show_seats.hold_id` bị xóa khi hold hết hạn, nên nếu không có bảng này, một khoản thanh toán đến sau khi hết hạn sẽ không biết phải bán ghế nào.

**Các index quan trọng**

- `show_seats (show_id, status) WHERE status = 'AVAILABLE'`: partial index để dựng sơ đồ ghế còn trống.
- `holds (user_id, show_id) WHERE status IN ('HELD', 'PAYING', 'CONFIRMED')`: đếm số vé mỗi người đã giữ và đã mua, để kiểm tra giới hạn 8 vé mỗi đêm. Phải đếm trên `holds` chứ không trên `orders`, vì ghế đang giữ cũng tính vào giới hạn.
- `holds (expires_at) WHERE status = 'HELD'`: cho job nhả ghế giữ đã hết hạn. Hold ở trạng thái `PAYING` không nằm trong index này nên job không đụng tới.
- `tickets (order_id)` và `tickets (qr_code)`.
- Partition `orders` và `tickets` theo `show_id` hoặc theo tháng khi dữ liệu lớn.

**Dữ liệu cần nhất quán mạnh và dữ liệu chấp nhận nhất quán cuối**

| Nhất quán mạnh (Postgres primary) | Nhất quán cuối (cache hoặc replica) |
| --- | --- |
| Trạng thái `show_seats` và tồn kho GA | Danh sách sự kiện, trang chi tiết |
| `orders` và `payments` (có idempotency) | Sơ đồ ghế hiển thị (trễ 1–2 giây được) |
| Giới hạn 8 vé mỗi người mỗi đêm, cộng giới hạn riêng của từng đợt nếu có | Vị trí trong hàng đợi |
| `tickets.checked_in_at` (QR chỉ quét được 1 lần) | Thống kê và báo cáo cho BTC |

**Bốn thao tác cốt lõi**

```sql
-- 1. Giữ ghế: chạy trong MỘT transaction
BEGIN;

-- Khóa theo cặp (user, show) để hai tab của cùng một người không cùng vượt giới hạn
SELECT pg_advisory_xact_lock(hashtextextended($user_id || ':' || $show_id, 0));

-- Đếm số ghế người này đang giữ, đang thanh toán và đã mua trong show
SELECT COALESCE(SUM(qty), 0) AS used
FROM holds
WHERE user_id = $user_id AND show_id = $show_id
  AND status IN ('HELD', 'PAYING', 'CONFIRMED');
-- used + số ghế yêu cầu > 8 → ROLLBACK, trả 422 PURCHASE_LIMIT_EXCEEDED
-- Nếu sale_phases.max_per_user nhỏ hơn 8 thì kiểm tra thêm theo phase_id cùng cách

INSERT INTO holds (user_id, show_id, phase_id, qty, expires_at, status)
VALUES ($user_id, $show_id, $phase_id, $qty, now() + interval '10 minutes', 'HELD')
RETURNING id;

-- Conditional UPDATE: nguyên tử, không có race condition
UPDATE show_seats
SET status = 'HELD', hold_id = $hold_id
WHERE show_id = $show_id AND seat_id = ANY($seat_ids) AND status = 'AVAILABLE';
-- Số dòng bị ảnh hưởng nhỏ hơn số ghế yêu cầu → ROLLBACK, trả 409 SEAT_UNAVAILABLE

COMMIT;

-- 2. Chuyển sang thanh toán: khi tạo đơn và đưa khách sang cổng thanh toán
UPDATE holds
SET status = 'PAYING', expires_at = now() + interval '5 minutes'
WHERE id = $hold_id AND user_id = $user_id
  AND status = 'HELD' AND expires_at > now();
-- 0 dòng → hold đã hết hạn, trả 410 HOLD_EXPIRED

-- 3. Job dọn ghế: chỉ nhả hold HELD đã hết hạn, không đụng tới PAYING
WITH expired AS (
  UPDATE holds SET status = 'EXPIRED'
  WHERE status = 'HELD' AND expires_at < now()
  RETURNING id
)
UPDATE show_seats SET status = 'AVAILABLE', hold_id = NULL
WHERE hold_id IN (SELECT id FROM expired);

-- 4. Check-in: mỗi QR chỉ dùng được một lần
UPDATE tickets SET checked_in_at = now()
WHERE qr_code = $qr AND checked_in_at IS NULL;
-- 0 dòng → vé không tồn tại hoặc đã quét, trả valid: false
```

### 4.3 Thiết kế API

Dùng REST, đánh phiên bản trên URL (`/v1`), xác thực bằng JWT. Các endpoint thuộc luồng mua phải gửi thêm `Admission-Token`, là token cấp khi người dùng ra khỏi hàng đợi.

```text
GET    /v1/events?city=HN&cursor=abc&limit=20        → { items[], next_cursor }
GET    /v1/shows/{showId}/seatmap                    → { sections[], availability }   (cache Redis/CDN)

POST   /v1/shows/{showId}/queue                      → { queue_token }
GET    /v1/queue/{queueToken}                        → { position, status: WAITING|ADMITTED,
                                                         admission_token?, poll_after_ms }

POST   /v1/shows/{showId}/verify                     (REAL FAN, mã membership, BIN thẻ)
       { answers[], membership_code? }               → { verified: true }

POST   /v1/holds              Headers: Admission-Token, Idempotency-Key
       { show_id, seat_ids[] } | { category_id, qty } → { hold_id, expires_at }
DELETE /v1/holds/{holdId}                            → 204   (khách bỏ chọn, hold sang RELEASED, nhả ghế)

POST   /v1/orders             Headers: Idempotency-Key
       { hold_id, payment_method }                   → { order_id, payment_url, status: PENDING }

POST   /v1/payments/webhook   (cổng thanh toán gọi, kiểm tra chữ ký HMAC)
GET    /v1/orders/{orderId}                          → { status, tickets[] }
GET    /v1/me/tickets?cursor=…                       → { items[], next_cursor }

POST   /v1/checkin            (app nhân viên soát vé) { qr_code } → { valid, seat, category }
```

**Phân trang:** dùng cursor (keyset trên `(starts_at, id)`) thay cho offset, vì offset chậm và dễ trùng hoặc sót mục khi dữ liệu thay đổi.

**Xử lý lỗi:** dùng một format chung `{ "error": { "code": "SEAT_UNAVAILABLE", "message": "...", "details": {...} } }`.

| HTTP | code | Khi nào |
| --- | --- | --- |
| 403 | `NOT_ADMITTED`, `GEO_BLOCKED`, `NOT_VERIFIED` | Chưa qua hàng đợi, IP hoặc VPN bị chặn, chưa xác thực fan |
| 409 | `SEAT_UNAVAILABLE` | Ghế đã có người giữ hoặc đã bán |
| 410 | `HOLD_EXPIRED` | Hết thời gian giữ ghế |
| 422 | `PURCHASE_LIMIT_EXCEEDED` | Vượt giới hạn 8 vé mỗi đêm, hoặc giới hạn riêng của đợt |
| 429 | `RATE_LIMITED` | Kèm header `Retry-After` |

**Rate limiting:** dùng token bucket trên Redis, chặt dần theo mức độ nhạy cảm của endpoint:

- Duyệt sự kiện: thoáng, chủ yếu phục vụ từ cache.
- `GET /queue`: server quy định nhịp poll qua `poll_after_ms` để kiểm soát tải.
- `POST /holds` và `/verify`: giới hạn theo user, IP và thiết bị, ví dụ vài request mỗi phút.

**Idempotency:** bắt buộc với `holds`, `orders` và webhook thanh toán. Khi người dùng bấm "Thanh toán" hai lần hoặc mạng retry, hệ thống trả lại đúng kết quả cũ thay vì tạo đơn mới.

**Versioning:** dùng `/v1` trên URL. Thay đổi phá vỡ tương thích thì lên `/v2` và giữ `/v1` song song một thời gian, vì app mobile cũ không tự cập nhật ngay.

---

## 5. Kiến trúc tổng quan

```mermaid
flowchart TB
    web[Web] --> cdn
    mobile[Mobile app] --> cdn
    scanner[App soát vé] --> cdn
    cdn["CDN + WAF<br/>cache tĩnh, chặn bot, lọc IP/VPN"] --> lb["Load balancer (L7)"]
    lb --> gw["API gateway<br/>JWT, rate limit, admission token"]
    gw --> catalog["Catalog<br/>sự kiện, sơ đồ ghế"]
    gw --> queue["Queue/Verify<br/>phòng chờ"]
    gw --> booking["Booking<br/>giữ ghế, đơn"]
    gw --> ticketing["Ticketing<br/>vé QR, soát vé"]
    catalog --> redis[("Redis cluster<br/>cache, hàng đợi, rate limit")]
    queue --> redis
    booking --> pg[("PostgreSQL<br/>nguồn sự thật")]
    pg --> kafka[["Kafka<br/>outbox, email"]]
    kafka --> ticketing

    classDef svc fill:#3b3486,stroke:#6c63d8,color:#ffffff
    classDef store fill:#0f5a46,stroke:#2f9e7d,color:#ffffff
    class gw,catalog,queue,booking,ticketing svc
    class redis,pg,kafka store
```

### 5.1 Các thành phần

**Load balancer.** Dùng L7 (ví dụ AWS ALB), đặt sau CDN + WAF. Lớp edge xử lý trước phần lớn tải: trả tài nguyên tĩnh và trang sự kiện từ cache, chặn bot, lọc IP và VPN theo luật của BTC, chống DDoS. Vì vậy chỉ khoảng 30–60k RPS thực sự đi tới load balancer, thay vì toàn bộ lưu lượng của 300k người dùng. Load balancer làm health check và trải đều request qua nhiều AZ.

**API servers.** Tách thành 4 service stateless, chạy trên Kubernetes và auto-scale riêng. Trước đó là một API gateway lo xác thực JWT, rate limit bằng Redis, kiểm tra admission token và định tuyến `/v1`.

| Service | Việc chính | Đặc điểm tải |
| --- | --- | --- |
| Catalog | Danh sách sự kiện, sơ đồ ghế, tình trạng còn vé | Gần như chỉ đọc, phục vụ từ cache |
| Queue/Verify | Phòng chờ, cấp admission token, REAL FAN, mã membership, kiểm tra BIN thẻ | Đọc rất nhiều (poll vị trí), ghi ít |
| Booking | Giữ ghế, tạo đơn, gọi cổng thanh toán, nhận webhook | Ghi ít nhưng cần nhất quán mạnh |
| Ticketing | Phát vé QR, gửi email và push, check-in | Bất đồng bộ, tăng đột biến lúc mở cổng sân |

Lý do tách Booking khỏi Catalog: hai bên scale theo kiểu khác nhau. Nếu phần đọc bị quá tải thì phần ghi đơn vẫn phải sống.

**Cache layer (Redis cluster)**, có TTL theo từng loại dữ liệu:

- Trang sự kiện: 1–5 phút.
- Sơ đồ ghế còn trống: 1–2 giây, hoặc cập nhật khi trạng thái ghế thay đổi.
- Admission token: 10–15 phút.
- Rate-limit bucket: theo cửa sổ thời gian.

Ngoài cache, Redis còn giữ hàng đợi ảo theo mô hình số thứ tự: `INCR` cấp số cho người vào hàng, biến `serving` cho biết đã cho vào tới số nào.

**Database.** PostgreSQL chạy primary + standby đồng bộ (Multi-AZ), thêm read replica cho báo cáo, và PgBouncer đứng trước. Chỉ Booking và Ticketing được ghi vào primary.

### 5.2 Luồng chính

**Luồng mua vé (ghi):**

1. Client vào phòng chờ. Queue service cấp số thứ tự bằng `INCR`. Người vào trước giờ mở bán được xáo trộn ngẫu nhiên rồi mới cấp số. Client hỏi vị trí theo nhịp `poll_after_ms`, với vị trí = số của mình − `serving`.
2. Admission worker tăng `serving` theo nhịp cố định. Ví dụ hệ thống chịu được khoảng 200 lượt giữ ghế mỗi giây thì tăng 200 mỗi giây. Khi số của người dùng ≤ `serving`, lượt hỏi tiếp theo trả về admission token.
3. Người dùng qua bước xác thực (REAL FAN, membership, BIN thẻ) để mở khóa đợt bán tương ứng.
4. Booking giữ ghế trong một transaction: khóa theo cặp (user, show), kiểm tra giới hạn 8 vé, rồi chạy conditional `UPDATE` trên Postgres. Hold ở trạng thái `HELD` và hết hạn sau 10 phút. Khi người dùng bấm thanh toán, Booking tạo đơn kèm idempotency key, chuyển hold sang `PAYING` với hạn 5 phút, rồi chuyển người dùng sang cổng thanh toán.
5. Cổng thanh toán gọi webhook về. Booking chuyển hold sang `CONFIRMED`, ghế sang `SOLD`, đơn sang `PAID`, và ghi một sự kiện vào bảng outbox. Cả bốn việc nằm trong cùng một transaction.
6. Bảng outbox được đẩy sang Kafka. Ticketing nhận sự kiện, sinh QR và gửi email. Đồng thời Catalog xóa hoặc cập nhật cache sơ đồ ghế.

**Luồng duyệt sự kiện (đọc):** Client → CDN (cache hit) → nếu miss thì qua Catalog → Redis → nếu vẫn miss thì đọc Postgres replica. Luồng này không bao giờ chạm tới primary.

### 5.3 Các quyết định kiến trúc cần nói rõ

- **Hàng đợi là van an toàn của cả hệ thống.** Hàng đợi biến 300k người tới cùng lúc thành một dòng đều mà hệ thống tính trước được. Postgres chỉ thấy vài trăm request ghi mỗi giây, nên một primary là đủ.
- **Dùng outbox pattern thay cho ghi Postgres rồi gửi Kafka riêng.** Nếu hai bước tách rời, service có thể chết giữa chừng: tiền đã trừ, ghế đã bán nhưng không có vé. Outbox ghi sự kiện cùng transaction với dữ liệu nên không mất.
- **Job dọn ghế giữ hết hạn.** Một worker chạy mỗi vài giây, chỉ nhả các hold `HELD` đã quá hạn và trả ghế về `AVAILABLE`. Job này không bao giờ nhả hold `PAYING`, vì khách có thể đã trả tiền mà webhook chưa về. Hold `PAYING` quá hạn do job đối soát xử lý (xem phần Fallback). Nếu webhook vẫn về sau khi ghế đã bị nhả, hệ thống kiểm tra lại: ghế còn trống thì chốt đơn, không còn thì hoàn tiền tự động.
- **App soát vé cần chạy được offline.** Sóng di động ở sân 40k người thường nghẽn. App tải trước danh sách vé của cổng mình phụ trách, quét QR tại chỗ rồi đồng bộ lại sau. Trade-off: có thể có hai cổng cùng quét một vé trong lúc mất mạng. Giảm rủi ro bằng cách gán mỗi hạng vé vào một cổng cố định.
- **Điểm lỗi đơn và cách giảm thiểu:**
    - Redis chết thì người dùng mất vị trí trong hàng, nhưng không bị bán trùng vé. Giảm thiểu bằng Redis có replica và Sentinel/Cluster.
    - Postgres primary chết thì failover sang standby đồng bộ trong khoảng 30 giây. Trong lúc đó tạm dừng cho người vào từ hàng đợi.
    - Cổng thanh toán lỗi thì dùng circuit breaker và chuyển sang cổng dự phòng.

---

## 6. Điểm nghẽn, scale và độ tin cậy

### 6.1 Hệ thống sẽ nghẽn ở đâu trước

| Điểm nghẽn | Vì sao | Cách xử lý |
| --- | --- | --- |
| Hot key hàng đợi trên Redis | 300k người poll vị trí mỗi 5–10 giây, tức khoảng 60k lệnh `ZRANK` mỗi giây, cùng dồn vào một key trên một shard | Bỏ `ZRANK` và dùng **mô hình số thứ tự**. Khi người dùng vào hàng, hệ thống cấp số `my_no = INCR` một lần. Admission worker tăng dần biến `serving`. Vị trí trong hàng = `my_no − serving`. Như vậy mọi lượt poll chỉ đọc một giá trị, có thể cache trong RAM của mỗi pod khoảng 1 giây. Gần như không còn tải lên Redis. |
| Công bằng khi mở bán | Ai vào phòng chờ sớm trước giờ mở bán sẽ được lợi | Mọi người vào trước T0 được xếp **ngẫu nhiên** vào hàng (tương tự cách Ticketmaster làm). Người vào sau T0 xếp theo thứ tự đến. |
| Hot row trên Postgres | Vé GA và các khu ghế "hot" dồn nhiều request ghi vào cùng một dòng | Chia bộ đếm GA thành N dòng con. Gán ghế theo khu cho các worker khác nhau. Lượt người vào từ hàng đợi đã giới hạn số người tranh nhau cùng lúc. |
| Connection tới Postgres | Mỗi pod mở pool riêng, auto-scale lên 100 pod là cạn connection | Dùng PgBouncer ở transaction mode. Giới hạn tổng connection của từng service. |
| Cổng thanh toán | Mỗi cổng có rate limit riêng, thường vài trăm TPS | Đặt nhịp cho người vào từ hàng đợi không vượt tổng TPS các cổng. Phân bổ thanh toán qua nhiều cổng. |
| Gửi email | 40k email trong 1–2 giờ | Gửi bất đồng bộ qua Kafka. Vé luôn có sẵn trong mục "Vé của tôi", email chỉ là kênh phụ. |
| Cổng soát vé | 40k người vào sân trong khoảng 2 giờ | Soát vé offline-first, chia hạng vé theo từng cổng (chi tiết ở mục 6.3). |

### 6.2 Single points of failure

| Thành phần | Nếu hỏng thì sao | Giải pháp |
| --- | --- | --- |
| Load balancer | Toàn bộ hệ thống mất truy cập | Dùng LB managed, trải trên 3 AZ. Báo trước nhà cung cấp cloud để pre-warm trước giờ mở bán. |
| API pods | Mất một phần năng lực xử lý | Tối thiểu 3 replica mỗi service, trải đều các AZ, có PodDisruptionBudget. |
| Admission worker | Không ai được vào mua, hàng đợi đứng yên | Có nhiều instance nhưng dùng leader election (Kubernetes Lease) để chỉ một instance tăng `serving`. Leader chết thì instance khác lên thay trong vài giây. |
| Redis (hàng đợi) | Người dùng mất vị trí trong hàng | Bật replica và auto failover. Bật AOF `everysec` nên mất tối đa khoảng 1 giây dữ liệu. |
| Postgres primary | Không bán được vé | Standby đồng bộ ở AZ khác, Patroni hoặc RDS Multi-AZ tự failover trong khoảng 30 giây. RPO = 0. |
| Kafka | Vé chậm phát | 3 broker, `replication.factor=3`, `min.insync.replicas=2`. Outbox vẫn giữ sự kiện trong lúc Kafka chết. |
| Cổng thanh toán | Người mua không trả tiền được | Tích hợp tối thiểu 2 cổng, có circuit breaker để tự chuyển cổng. |
| Region | Sập toàn bộ | Chỉ chạy một region (gần Việt Nam). DR ở region khác theo dạng warm standby, RTO khoảng 30–60 phút. Nếu sự cố rơi vào khung mở bán, BTC dời giờ bán. Trade-off: chạy active-active đa vùng quá tốn so với lợi ích. |
| Con người | Một lần deploy lỗi giữa giờ mở bán | Đóng băng deploy (deploy freeze) từ 24 giờ trước mỗi đợt bán lớn. Dùng feature flag để tắt nhanh tính năng có vấn đề. |

### 6.3 Fallback và xử lý lỗi

**Nguyên tắc chung:** luồng đọc chấp nhận trả dữ liệu cũ (fail open, stale), luồng mua thì đóng lại khi có lỗi (fail closed). Trả dữ liệu cũ vẫn tốt hơn trả lỗi. Nhưng không bao giờ được bán vé dựa trên dữ liệu cũ.

- **Cache hỏng:**
    - CDN dùng `stale-while-revalidate` và `stale-if-error`, nên trang sự kiện vẫn hiển thị.
    - Catalog đọc thẳng từ replica, có request coalescing (singleflight) để 10k request cùng lúc chỉ tạo 1 query. Có circuit breaker để tránh dồn toàn bộ tải xuống DB (cache stampede).
    - Sơ đồ ghế cũ vài giây không sao. Người dùng chọn trúng ghế đã bán thì nhận lỗi 409 và chọn ghế khác.
- **Redis hàng đợi hỏng:** tạm dừng cho người vào. Người dùng thấy trang chờ tĩnh từ CDN. Tuyệt đối không mở cửa cho tất cả vào cùng lúc, vì DB sẽ sập ngay.
- **Service xác thực REAL FAN hỏng:** tạm dừng cho người vào chứ không bỏ qua bước xác thực. Bỏ qua thì bot tràn vào.
- **Mất webhook thanh toán:** job đối soát quét các hold `PAYING` đã quá hạn 5 phút và gọi API trạng thái của cổng thanh toán.
    - Đã thanh toán: chốt đơn như khi nhận được webhook.
    - Thất bại hoặc không có giao dịch: chuyển hold sang `EXPIRED` và nhả ghế.
    - Cổng vẫn báo đang xử lý: gia hạn thêm 2 phút, tối đa 3 lần, sau đó coi như thất bại.
- **Tiền đã trừ nhưng ghế đã bị nhả:** nếu ghế còn trống thì chốt đơn, nếu không thì hoàn tiền tự động và thông báo cho khách.
- **Phát vé hoặc gửi email lỗi:** retry với exponential backoff. Lỗi quá số lần thì đưa vào dead-letter queue để xử lý tay. Vé vẫn xem được trong app.
- **Load shedding khi quá tải**, theo thứ tự ưu tiên: thanh toán > giữ ghế > duyệt sự kiện. Duyệt sự kiện bị cắt trước, trả 503 kèm `Retry-After`.
- **Xử lý network partition:**
    - Postgres dùng commit đồng bộ (`synchronous_commit`): nếu mất kết nối tới standby thì dừng ghi chứ không ghi một nửa. Đây là chọn CP. Patroni có fencing để tránh hai primary cùng tồn tại (split-brain).
    - Redis đặt `min-replicas-to-write` để primary đã bị tách khỏi cluster không nhận ghi. Kể cả khi mất dữ liệu, Redis không phải nguồn sự thật nên không bán trùng vé.
    - Mạng ở sân bị mất: app soát vé quét QR offline bằng danh sách vé đã tải trước, đồng bộ lại khi có mạng. Mỗi hạng vé chỉ vào một cổng, nên mỗi vé chỉ có thể bị quét trùng trên cùng một thiết bị, và thiết bị tự phát hiện được.

### 6.4 Redundancy và scale

- **3 AZ cho mọi thành phần.** Redis cluster gồm nhiều shard, mỗi shard có 1 replica ở AZ khác. Postgres có 1 standby đồng bộ và 2 replica bất đồng bộ, kèm backup PITR.
- **Auto-scaling không đủ nhanh cho đỉnh tải xảy ra trong vài giây.** Cần **pre-scale theo lịch** 30–60 phút trước giờ mở bán, dựa trên số người đăng ký quan tâm. HPA chỉ là lớp dự phòng. Đồng thời làm nóng sẵn cache CDN, pool connection tới DB và load balancer.
- **Load test trước mỗi đợt bán lớn** ở mức gấp 2 tải dự kiến (k6 hoặc Locust), mô phỏng đúng 300k người vào phòng chờ và poll.
- **Năng lực mục tiêu:**
    - Phòng chờ: 500k người đồng thời.
    - Đọc: 100k RPS ở edge.
    - Giữ ghế: 500 TPS.
    - Postgres primary: dưới 40% CPU lúc cao điểm.

### 6.5 Monitoring

- **Chỉ số kỹ thuật:**
    - Độ trễ p50/p95/p99 theo từng endpoint.
    - Tỷ lệ lỗi theo mã: 409 là bình thường, 5xx là có vấn đề.
    - Replication lag, lock wait và số connection của Postgres.
    - CPU và hot key của Redis.
    - Consumer lag của Kafka.
- **Chỉ số nghiệp vụ (quan trọng hơn):**
    - Độ sâu hàng đợi, nhịp cho người vào, thời gian chờ trung bình.
    - Tỷ lệ chuyển đổi từ giữ ghế → đơn → thanh toán thành công, tách theo từng cổng thanh toán.
    - Số vé còn lại.
    - Tỷ lệ bot bị chặn và tỷ lệ trả lời sai REAL FAN.
- **Kiểm tra bán trùng:** liên tục so số vé đã phát với số ghế `SOLD` cho từng show. Chênh lệch khác 0 là báo động mức cao nhất.
- **Log và trace:** log có cấu trúc dạng JSON, mỗi request mang `request_id`/`trace_id` xuyên suốt các service (OpenTelemetry). Không ghi số thẻ, chỉ ghi `user_id` đã hash.
- **Cảnh báo theo SLO.** Mỗi đợt mở bán có một dashboard theo dõi tập trung (war room) và người trực sẵn sàng.

---

## 7. Trade-offs và hướng mở rộng

| # | Ưu tiên | Đánh đổi | Vì sao |
| --- | --- | --- | --- |
| 1 | **Nhất quán hơn sẵn sàng** trên luồng mua vé (CP) | Khi Postgres failover, việc bán vé dừng khoảng 30 giây | Bán trùng một ghế còn tệ hơn nhiều so với tạm dừng 30 giây. Bán trùng gây khủng hoảng truyền thông, phải hoàn tiền và mất uy tín với BTC. |
| 2 | **Hàng đợi ảo kiểm soát số người vào**, thay vì scale phần ghi | Người dùng phải chờ, có khi vài chục phút | Hàng đợi biến tải 300k người thành vài trăm lượt ghi mỗi giây, đoán trước được, công bằng. Nhờ đó toàn bộ phía sau đơn giản hơn. |
| 3 | **Một Postgres primary** thay vì database phân tán | Có trần ghi, không scale ngang được | Quyết định số 2 đã giữ lượng ghi nhỏ. ACID và SQL giúp đội phát triển nhanh và ít lỗi hơn. |
| 4 | **Một region, DR dự phòng nóng (warm standby)** | Nếu cả region sập thì phục hồi mất 30–60 phút | Khoảng 90% người mua ở Việt Nam. Chạy active-active đa vùng tốn gấp đôi chi phí mà ít khi dùng tới. |
| 5 | **Cho phép đọc dữ liệu cũ** ở phần duyệt sự kiện | Sơ đồ ghế có thể lệch vài giây, người dùng thỉnh thoảng gặp lỗi 409 | Cache giúp chịu lượng đọc gấp khoảng 100 lần lượng ghi. Lệch vài giây không gây hại vì bước giữ ghế vẫn kiểm tra lại trên Postgres. |
| 6 | **Xác thực ngay trong luồng mua** (REAL FAN, lọc IP/VPN) | Thêm một bước, và có thể chặn nhầm fan thật (người ở nước ngoài dùng VPN, người trả lời sai) | Bot và phe vé là vấn đề lớn nhất của bán vé concert. Chặn ngay từ đầu rẻ hơn nhiều so với xử lý vé đã bị bán lại. |
| 7 | **Phát vé bất đồng bộ** qua outbox và Kafka | Vé tới chậm vài giây sau khi thanh toán | Luồng thanh toán không bị kẹt vì email hay dịch vụ tạo QR, và không bao giờ mất vé. |
| 8 | **Soát vé offline-first** | Có rủi ro nhỏ quét trùng một vé trong lúc mất mạng | Mạng di động ở sân 40k người gần như chắc chắn nghẽn. Để khán giả kẹt ở cổng là lỗi lớn hơn. |

Điểm chung của các quyết định trên: **ưu tiên đúng và công bằng trên luồng tiền và vé, chấp nhận chậm hoặc cũ ở mọi chỗ khác.**

### 7.1 Nếu có thêm thời gian hoặc tải tăng 10 lần

Tải gấp 10 nghĩa là khoảng 3 triệu người vào phòng chờ, nhiều show lớn mở bán cùng lúc, hoặc CTicket mở rộng ra Đông Nam Á.

**Scale hạ tầng**

- **Chuyển phòng chờ ra hẳn edge** (Cloudflare Workers hoặc Lambda@Edge). Token được ký số nên edge tự xác minh được, origin chỉ còn thấy những người đã được cho vào. Như vậy 3 triệu người poll không chạm tới server.
- **Kiến trúc dạng cell:** mỗi show cực lớn chạy trên một cụm riêng (cell) gồm Booking, Redis và Postgres riêng. Show này bị dồn tải không kéo show khác chết theo.
- **Shard Postgres theo `show_id`** (dùng Citus hoặc tự shard ở tầng ứng dụng). Đây là khóa shard tự nhiên, vì không có transaction nào cần ghi qua nhiều show.
- **Tách phần phân tích ra khỏi Postgres:** dùng CDC đẩy dữ liệu sang ClickHouse hoặc BigQuery để làm báo cáo cho BTC, không đọc từ replica nữa.

**Thay đổi mô hình bán vé**

- **Đăng ký trước rồi bốc thăm** (kiểu Verified Fan của Ticketmaster), thay cho cuộc đua giành vé lúc T0. Fan đăng ký và xác thực trong vài ngày, hệ thống bốc thăm ngẫu nhiên, người trúng nhận mã mua vé theo khung giờ. Cách này **xóa hẳn đỉnh tải ở T0**, và bot không còn lợi thế về tốc độ. Đây là thay đổi có tác động lớn nhất.
- **Chợ bán lại chính thức có trần giá**, cộng với **QR động** đổi mã sau mỗi vài giây nên ảnh chụp màn hình vé không dùng được. Cách này đánh trực tiếp vào chợ đen. Ở show BIGBANG, vé phe từng bị đẩy lên gấp khoảng 10 lần giá gốc.
- **Định danh theo tên trên vé, có eKYC** cho các show cầu vượt xa cung.

**Chống bot thông minh hơn**

- Fingerprint thiết bị kết hợp chấm điểm hành vi bằng machine learning (tốc độ click, đường đi của chuột), dùng thay cho luật cố định.
- Giới hạn mỗi tài khoản đã xác thực số điện thoại chỉ được một vị trí trong hàng đợi, để một người không chiếm chỗ bằng 10 tab hay 10 thiết bị.

**Vận hành**

- Chủ động gây lỗi để tập dượt (chaos engineering / game day) trước mỗi đợt bán lớn: tắt hẳn một AZ, kill Redis primary, giả lập cổng thanh toán chậm.
- Sơ đồ ghế cập nhật real-time qua SSE thay vì poll.

### 7.2 Điểm yếu còn lại

- **Phụ thuộc cổng thanh toán bên ngoài.** Chỉ giảm nhẹ được bằng cách dùng nhiều cổng, không loại bỏ được.
- **Mất trạng thái hàng đợi khi Redis failover.** Có thể mất khoảng 1 giây dữ liệu người vào hàng, và những người đó phải vào lại.
- **Xác thực vẫn có thể bị vượt qua.** Bot giỏi vẫn có thể giải câu hỏi REAL FAN bằng LLM. Chống bot là cuộc đua không có điểm kết thúc, phải cập nhật liên tục.
