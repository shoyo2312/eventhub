# Các tình huống thành công và thất bại

Tài liệu này liệt kê các tình huống có thể xảy ra trong thực tế với từng chức năng của EventHub: code hiện tại xử lý thế nào và hướng giải quyết nếu còn hở. Danh sách được rút ra từ code tại commit `97d490e`. Các mục có ghi "đã test thật" đã được kiểm chứng với SePay ở chế độ Test.

Ký hiệu: ✅ code đã xử lý đúng. ⚠️ code chưa xử lý, hoặc có rủi ro khi chạy thật; cột cuối là hướng giải quyết đề xuất.

---

## 1. Đăng ký, đăng nhập, quên mật khẩu (`app/auth/router.py`)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 1 | Đăng ký hợp lệ | ✅ 201, tạo tài khoản với role `customer` | — |
| 2 | Email đã tồn tại, kể cả khác chữ hoa/thường | ✅ 409 `EMAIL_TAKEN`. DB có unique index trên `lower(email)` | — |
| 3 | Hai request đăng ký cùng email cùng lúc | ✅ Unique index trong DB chặn, request sau nhận 409 | — |
| 4 | Mật khẩu ngắn hơn 10 ký tự, email sai định dạng | ✅ 422 `VALIDATION_ERROR` | — |
| 5 | Tự gửi `role: admin` khi đăng ký | ✅ Bị bỏ qua, luôn là `customer` | — |
| 6 | Đăng nhập đúng | ✅ Nhận JWT, hết hạn sau 1 giờ | — |
| 7 | Sai mật khẩu hoặc email không tồn tại | ✅ Cùng trả 401 `INVALID_CREDENTIALS` với thời gian xử lý như nhau, nên không dò ra được email nào có tài khoản | — |
| 8 | ⚠️ Dò mật khẩu hàng nghìn lần | Không giới hạn số lần thử | Giới hạn tần suất theo IP và email bằng Redis (Redis đã có sẵn) |
| 9 | Quên mật khẩu với email có thật | ✅ 202, gửi link có hạn 30 phút. DB chỉ lưu hash của token | — |
| 10 | Quên mật khẩu với email không tồn tại | ✅ Vẫn trả 202, nên không lộ email nào có tài khoản | — |
| 11 | ⚠️ Gửi yêu cầu quên mật khẩu liên tục | Mỗi lần sinh token và gửi một email, có thể bị dùng để spam hộp thư người khác | Giới hạn, ví dụ 3 lần/giờ cho mỗi email |
| 12 | Dùng link reset hai lần, hoặc hai tab dùng cùng lúc | ✅ Một lệnh UPDATE có điều kiện, chỉ một lần thành công. Lần sau nhận 422 `INVALID_RESET_TOKEN` | — |
| 13 | Link quá 30 phút, hoặc token sai | ✅ 422 `INVALID_RESET_TOKEN` | — |
| 14 | Có nhiều link reset rồi dùng một link | ✅ Các link còn lại cũng bị vô hiệu | — |
| 15 | ⚠️ Gửi email reset thất bại (SMTP lỗi) | Người dùng đã nhận 202 nhưng không có email. Lỗi chỉ nằm trong log server | Người dùng bấm gửi lại. Nếu cần chắc chắn thì chuyển việc gửi email qua outbox như email vé |
| 16 | ⚠️ Link reset trỏ tới `{PUBLIC_BASE_URL}/reset-password` | Frontend chưa có trang này | Thêm biến `FRONTEND_URL` khi làm frontend |
| 17 | ⚠️ Đổi mật khẩu vì bị lộ, nhưng kẻ gian đang giữ JWT cũ | JWT cũ vẫn dùng được tới khi hết hạn, tối đa 1 giờ | Thêm cột `password_changed_at` và từ chối token có `iat` cũ hơn |

## 2. Token và phân quyền (`app/auth/security.py`)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 18 | Không có token, hoặc token sai hay hết hạn, khi gọi API cần đăng nhập | ✅ 401 `UNAUTHENTICATED` | — |
| 19 | Token hết hạn khi xem trang công khai | ✅ Được coi là khách vãng lai, không báo lỗi | — |
| 20 | Gọi API của role khác, ví dụ customer gọi `/admin/*` | ✅ 403 `FORBIDDEN` | — |
| 21 | Admin đổi role của user | ✅ Có hiệu lực ngay ở request kế tiếp, vì role được đọc từ DB mỗi lần | — |
| 22 | ⚠️ Token hết hạn giữa lúc đang thanh toán (có hiệu lực 1 giờ) | 401, khách phải đăng nhập lại. Ghế giữ và đơn hàng vẫn còn | Thêm refresh token, hoặc để frontend tự đăng nhập lại |
| 23 | ⚠️ Admin tự hạ role của chính mình | Được phép. Có thể không còn admin nào | Chặn hạ role nếu đó là admin cuối cùng |
| 24 | ⚠️ Đổi customer thành organizer khi người đó đang có đơn | `GET /orders/{id}` và `/me/tickets` yêu cầu role `customer`, nên họ **không xem được đơn và vé của chính mình nữa** | Cho phép mọi role xem đơn của chính mình, hoặc chặn đổi role khi còn đơn hay vé |

## 3. Xem danh sách show (công khai, `app/catalog/router.py`)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 25 | Liệt kê show | ✅ Chỉ hiện show đã `PUBLISHED` và chưa diễn ra. Có giá thấp nhất và số ghế còn trống | — |
| 26 | Lọc theo thành phố hoặc khoảng ngày, phân trang | ✅ | — |
| 27 | Cursor phân trang bị sửa hoặc hỏng | ✅ 422 với lỗi chỉ vào `cursor` | — |
| 28 | ⚠️ Gõ `city=hanoi` trong khi dữ liệu là `Hanoi` | So khớp chính xác nên không ra kết quả | So sánh `lower(city)`, hoặc dùng danh sách thành phố cố định |
| 29 | Xem sự kiện chưa duyệt | ✅ 404 với người lạ. Chủ sự kiện và admin thì xem được | — |
| 30 | Sơ đồ ghế của show chưa publish | ✅ 404 | — |
| 31 | Sơ đồ ghế hiện `HELD` dù lượt giữ đã quá hạn | ✅ Worker nhả ghế sau tối đa khoảng 10 giây | — |
| 32 | Nhiều người cùng mở sơ đồ ghế khi mở bán | ✅ Sơ đồ ghế, danh sách show và trang sự kiện đã publish được cache 2 giây trong Redis. Giữ ghế luôn kiểm tra lại trong DB | — |

## 4. Organizer: sự kiện, poster, show, hạng vé, doanh thu

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 33 | Tạo sự kiện | ✅ Trạng thái `DRAFT` | — |
| 34 | Sửa sự kiện `DRAFT` hoặc `REJECTED` | ✅ Sửa sự kiện `REJECTED` sẽ đưa nó về `DRAFT` | — |
| 35 | Sửa sự kiện `PENDING_REVIEW` hoặc `PUBLISHED` | ✅ 409 `INVALID_STATE` | — |
| 36 | ⚠️ Sự kiện đã publish bị gõ sai tiêu đề | Không có cách nào sửa | Cho sửa tiêu đề và mô tả rồi tự gửi duyệt lại, hoặc để admin sửa |
| 37 | Sửa hoặc xem sự kiện của organizer khác | ✅ 404 nếu sự kiện chưa publish, 403 nếu đã publish | — |
| 38 | Poster là JPEG, PNG hoặc WebP, tối đa 5 MB | ✅ Nhận diện bằng nội dung file chứ không bằng tên file. Sự kiện quay về `DRAFT` | — |
| 39 | Poster lớn hơn 5 MB, hoặc là file `.exe` đổi tên thành `.jpg` | ✅ 422 `FILE_TOO_LARGE` hoặc `UNSUPPORTED_FILE` | — |
| 40 | Đổi poster khi sự kiện đã publish | ✅ 409 | — |
| 41 | ⚠️ Poster cũ không bao giờ bị xoá | Đầy dần ổ đĩa | Xoá file cũ khi thay poster, hoặc chuyển sang S3 hay R2 |
| 42 | ⚠️ Chạy nhiều instance app | Poster lưu ở ổ đĩa của từng máy nên máy khác không thấy | Dùng object storage như S3 hay R2 |
| 43 | ⚠️ Upload file hàng GB | Starlette vẫn nhận toàn bộ request body trước khi code đọc 5 MB đầu | Giới hạn kích thước body ở reverse proxy, ví dụ `client_max_body_size 6m` trong nginx |
| 44 | Gửi duyệt sự kiện không có show nào | ✅ 409 | — |
| 45 | Thêm show vào sự kiện đã publish | ✅ 409 | — |
| 46 | Show có giờ bắt đầu trong quá khứ | ✅ 422 | — |
| 47 | Một khu ghế của venue không thuộc hạng vé nào, thuộc hai hạng, hoặc không tồn tại | ✅ 422, kèm danh sách khu của venue | — |
| 48 | Hai hạng vé trùng tên | ✅ 422 | — |
| 49 | ⚠️ Đổi giờ diễn của show **đã publish và đã bán vé** | Được phép, không cần duyệt lại và không báo cho người đã mua | Bắt buộc admin duyệt, hoặc gửi email báo khách qua outbox |
| 50 | ⚠️ Đổi giá hạng vé khi show đang bán | Được phép. Vé đã bán giữ giá cũ. Khách đang giữ ghế sẽ thấy giá mới lúc thanh toán (`total` khác `estimated_total`) | Chấp nhận được. Nếu muốn chặt hơn thì khoá giá khi show đã publish |
| 51 | Xoá show đã có đơn `PAID` | ✅ 409 `SHOW_HAS_SALES` | — |
| 52 | Xoá show của sự kiện đã publish | ✅ 409, theo cùng quy tắc với việc thêm show | — |
| 53 | ⚠️ Huỷ cả sự kiện hoặc một show đã bán vé (ví dụ ca sĩ ốm) | Không có tính năng này | Thêm trạng thái `CANCELLED`, đánh dấu cần hoàn tiền mọi đơn `PAID` và gửi email báo khách |
| 54 | Xem doanh thu show của mình, hoặc admin xem doanh thu bất kỳ | ✅ Chỉ tính đơn `PAID`, theo giá đã chốt lúc bán | — |
| 55 | Xem doanh thu show của người khác | ✅ 404 | — |

## 5. Admin: venue, duyệt sự kiện, role

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 56 | Tạo venue | ✅ Sinh ghế theo đúng thứ tự khai báo | — |
| 57 | Tên khu hoặc tên hàng bị trùng, hàng có hơn 500 ghế | ✅ 422 | — |
| 58 | ⚠️ Venue rất lớn (giới hạn hiện tại 100 khu × 200 hàng × 500 ghế = 10 triệu ghế) | Lệnh INSERT quá lớn có thể bị timeout | Giới hạn tổng số ghế, ví dụ 100.000 |
| 59 | ⚠️ Venue nhập sai | Không có API sửa hay xoá venue | Cho sửa khi venue chưa có show nào dùng |
| 60 | Duyệt hoặc từ chối sự kiện | ✅ Chỉ khi đang `PENDING_REVIEW`, nếu không thì 409. Từ chối bắt buộc có lý do | — |
| 61 | Hai admin cùng duyệt một sự kiện | ✅ UPDATE có điều kiện nên chỉ một người thành công | — |
| 62 | ⚠️ Duyệt sự kiện có show đã qua giờ diễn trong lúc chờ duyệt | Vẫn publish được. Show đó tự ẩn và không giữ ghế được | Cảnh báo khi duyệt |

## 6. Giữ ghế (`POST /holds`)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 63 | Giữ 1–8 ghế còn trống | ✅ 201, giữ trong 10 phút | — |
| 64 | Hai người cùng giữ một ghế cùng lúc | ✅ Chỉ một người được (đã test 100 request × 50 vòng). Người kia nhận 409 `SEAT_UNAVAILABLE` kèm danh sách ghế | — |
| 65 | Giữ 3 ghế nhưng 1 ghế đã có người lấy | ✅ Không giữ ghế nào (tất cả hoặc không có gì) | — |
| 66 | Hai người giữ nhiều ghế chồng nhau | ✅ Không bị deadlock, vì ghế luôn được khoá theo thứ tự | — |
| 67 | Ghế không thuộc show, trùng ghế trong danh sách, 0 ghế hoặc hơn 8 ghế | ✅ 422 | — |
| 68 | Show chưa publish hoặc không tồn tại | ✅ 404 | — |
| 69 | Show đã bắt đầu | ✅ 409 | — |
| 70 | Đang có lượt giữ `HELD` hoặc `PAYING` cho cùng show | ✅ 409 `ACTIVE_HOLD_EXISTS` kèm `hold_id` | — |
| 71 | Lượt giữ cũ của chính mình đã quá hạn nhưng worker chưa dọn | ✅ Hết hạn ngay trong request, khách giữ ghế tiếp được | — |
| 72 | Đã mua 6 vé rồi giữ thêm 3 | ✅ 422 `PURCHASE_LIMIT_EXCEEDED`, `remaining: 2` | — |
| 73 | Hai tab giữ ghế cho cùng show cùng lúc | ✅ Khoá theo cặp (khách, show) nên request sau chờ request trước | — |
| 74 | Mạng chập, app gửi lại cùng `Idempotency-Key` | ✅ Trả lại đúng lượt giữ đã tạo | — |
| 75 | Cùng một key gửi cùng lúc cho hai show khác nhau | ✅ 422, lỗi chỉ vào header `Idempotency-Key` | — |
| 76 | ⚠️ Dùng lại key cũ cho **show khác hoặc ghế khác**, gửi lần lượt | Trả lại lượt giữ cũ một cách im lặng, khách tưởng đã giữ ghế mới | So sánh show và ghế với request gốc, nếu khác thì 422 |
| 77 | Thiếu header `Idempotency-Key` | ✅ 422 | — |
| 78 | Bỏ ghế đang giữ (`DELETE /holds/{id}`) | ✅ 204, ghế mở bán lại ngay | — |
| 79 | Bỏ ghế khi đã checkout (`PAYING`) | ✅ 409 `HOLD_NOT_ACTIVE` | — |
| 80 | ⚠️ Đã checkout rồi muốn đổi ghế | Bị kẹt: không bỏ được lượt giữ, không giữ ghế mới được. Phải chờ tối đa 5 + 3×2 = **11 phút** | Thêm `POST /orders/{id}/cancel` để đưa đơn `PENDING` về `EXPIRED`. Nếu khách lỡ chuyển tiền thì luồng chuyển khoản muộn sẽ xử lý |
| 81 | Xem lượt giữ đã quá hạn | ✅ Hiện `EXPIRED` ngay, không đợi worker dọn | — |
| 82 | Xem hoặc bỏ lượt giữ của người khác | ✅ 404 | — |
| 83 | ⚠️ Bot hoặc nhiều tài khoản giữ hết ghế rồi bỏ đó (giữ chỗ để đầu cơ) | Mỗi tài khoản giữ được 8 ghế trong 10 phút, tối đa 10 lần giữ mỗi phút. Show bật hàng chờ ảo chỉ cho vào theo tốc độ cố định. Nhiều tài khoản vẫn lách được | Giới hạn theo IP, dùng CAPTCHA khi mở bán |
| 84 | ⚠️ Một người dùng nhiều tài khoản để vượt giới hạn 8 vé | Không chặn được | Xác minh số điện thoại, hoặc giới hạn theo thẻ hay tài khoản ngân hàng |

## 7. Tạo đơn (`POST /orders`)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 85 | Tạo đơn từ lượt giữ `HELD` | ✅ Lượt giữ chuyển sang `PAYING`, khách có 5 phút. Giá được chốt, trả về mã `EVH…` và QR | — |
| 86 | Bấm "Thanh toán" hai lần với cùng key | ✅ Trả lại đúng đơn đã tạo | — |
| 87 | Bấm hai lần với key khác nhau | ✅ Lần sau nhận 409 `ORDER_ALREADY_EXISTS` kèm `order_id` | — |
| 88 | Lượt giữ đã quá hạn | ✅ 410 `HOLD_EXPIRED` | — |
| 89 | Lượt giữ đã bị bỏ | ✅ 409 `HOLD_NOT_ACTIVE` | — |
| 90 | Tạo đơn đúng lúc worker đang cho lượt giữ hết hạn | ✅ UPDATE có điều kiện nên chỉ một bên thắng | — |
| 91 | Lượt giữ của người khác | ✅ 404 | — |
| 92 | Mã thanh toán sinh ra bị trùng | ✅ Thử lại tối đa 5 lần. Xác suất trùng gần như bằng 0 (32^7 ≈ 34 tỷ mã) | — |
| 93 | Show sắp diễn: giữ ghế lúc 19:55, thanh toán lúc 20:03 cho show 20:00 | ✅ (đã sửa) `POST /orders` trả 409 `INVALID_STATE` khi show đã bắt đầu. Ghế được giữ tới khi lượt giữ hết hạn | — |
| 94 | ⚠️ `vietqr.app` bị lỗi | Ảnh QR không hiện, khách vẫn chuyển tay được | Tự tạo QR bằng `segno` theo chuẩn EMVCo |
| 95 | ⚠️ Cấu hình sai `BANK_ACCOUNT_NUMBER` hoặc `BANK_CODE` | Khách chuyển nhầm tài khoản và **mất tiền thật**. Code chỉ kiểm tra biến có giá trị hay không. Tài khoản BIDV cá nhân chỉ báo biến động số dư qua tài khoản ảo (VA) (đã thử ở Test mode), nên nếu điền số tài khoản chính thì khách vẫn chuyển được tiền nhưng đơn không bao giờ được xác nhận | Với BIDV, điền **số VA** vào `BANK_ACCOUNT_NUMBER`. Kiểm tra bằng một giao dịch thật 1.000 đ trước khi mở bán, xem tên người nhận trong app ngân hàng |

## 8. Webhook SePay (`POST /payments/sepay/webhook`)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 96 | Webhook hợp lệ | ✅ Trả `{"success": true}` (đã test thật) | — |
| 97 | Sai chữ ký, thiếu header hoặc chữ ký quá 5 phút | ✅ 401 `INVALID_SIGNATURE` | — |
| 98 | `SEPAY_WEBHOOK_SECRET` để trống | ✅ Từ chối mọi webhook. Ở production thì app không khởi động | — |
| 99 | ⚠️ Đổi secret trên SePay nhưng quên sửa `.env` | Mọi webhook bị 401, SePay gửi lại tối đa 7 lần rồi bỏ | Đối soát sẽ bù nếu có token. Thêm cảnh báo khi có nhiều 401 liên tiếp |
| 100 | ⚠️ Đồng hồ server lệch quá 5 phút | Mọi webhook bị 401 | Bật đồng bộ giờ NTP trên server |
| 101 | SePay gửi lại cùng một giao dịch, kể cả 20 lần | ✅ Chỉ xử lý một lần nhờ unique key, vẫn trả 200 | — |
| 102 | Giao dịch tiền ra (`transferType: out`) | ✅ Bỏ qua, trả 200 | — |
| 103 | Body không phải JSON hoặc thiếu trường | ✅ 422 | — |
| 104 | DB lỗi giữa chừng | ✅ Trả 500, không ghi gì. SePay gửi lại và xử lý bình thường | — |
| 105 | Mã thanh toán viết thường trong nội dung | ✅ Chuyển thành chữ hoa trước khi tìm | — |
| 106 | Ngân hàng chèn dấu cách hoặc gạch ngang, hoặc khách gõ `EVH ABC 1234` | ✅ (đã sửa) Tìm mã trong nội dung gốc trước. Không thấy thì bỏ mọi ký tự không phải chữ và số rồi tìm lại. Áp dụng cho cả webhook và đối soát | — |
| 107 | Khách gõ sai mã, ví dụ `0` thay cho `O` | ✅ `UNMATCHED`. Admin gắn giao dịch vào đúng đơn, xem #134 | — |
| 108 | Webhook SePay đặt "Tất cả tài khoản" và tiền vào một tài khoản khác | ✅ (đã sửa) Chỉ nhận giao dịch khi `BANK_ACCOUNT_NUMBER` trùng `accountNumber` (tài khoản chính) hoặc `subAccount` (VA). Giao dịch khác bị bỏ qua, ghi log và vẫn trả 200. Đối soát lọc theo `account_number` khi gọi API, nhưng **chưa kiểm chứng** bộ lọc này có khớp với số VA không (cần token) | — |
| 109 | App, tunnel hoặc server sập khi SePay gọi | SePay gửi lại (nếu đã bật). Nếu vẫn hỏng thì đối soát bù (cần token) | Ở dev không có token, nên đơn sẽ hết hạn rồi đi theo luồng chuyển khoản muộn |

## 9. Xác nhận thanh toán (`confirm_payment`): các tình huống về tiền

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 110 | Đúng số tiền, trong thời hạn | ✅ `PAID`, ghế chuyển sang `SOLD`, vé được phát (đã test thật) | — |
| 111 | Chuyển thiếu | ✅ (đã sửa) `UNDERPAID`: đơn vẫn `PENDING`, ghế vẫn giữ tới hạn thường lệ. `GET /orders/{id}` và QR chỉ đòi phần còn thiếu. Hết hạn mà vẫn thiếu thì `NEEDS_REVIEW`, nhả ghế, admin hoàn `amount_received` | — |
| 112 | Chuyển dư, ví dụ gõ 100.000 thay vì 10.000 | ✅ (đã sửa) Đơn `PAID`, vé được phát. Giao dịch bị gắn cờ `OVERPAID`, `refund_amount` chỉ là phần dư | — |
| 113 | Chuyển thiếu rồi chuyển thêm phần còn lại | ✅ (đã sửa) Tiền cộng dồn theo đơn, đủ thì `PAID`. Dư thì lần chuyển vượt mức bị gắn cờ `OVERPAID` | — |
| 114 | Chuyển hai lần cho đơn đã `PAID` | ✅ Lần 2 bị `DUPLICATE_PAYMENT` và gắn cờ (đã test thật) | — |
| 115 | Chuyển muộn: đơn đã hết hạn, ghế còn trống và chưa vượt giới hạn | ✅ Bán lại đúng các ghế đó, đơn thành `PAID` (`LATE_CONFIRMED`) | — |
| 116 | Chuyển muộn nhưng ghế đã có người mua | ✅ `NEEDS_REFUND`, gắn cờ | — |
| 117 | Chuyển muộn khi khách đã mua thêm vé, vượt giới hạn 8 | ✅ `NEEDS_REFUND` | — |
| 118 | Chuyển muộn trong lúc khách đang giữ ghế mới cho cùng show | ✅ Dùng chung khoá theo cặp (khách, show) nên không vượt giới hạn | — |
| 119 | Webhook và đối soát cùng xác nhận một đơn | ✅ Khoá dòng đơn hàng nên chỉ một bên ghi | — |
| 120 | Chuyển muộn **sau khi show đã diễn** | ✅ (đã sửa) Đơn đã hết hạn mà tiền về sau giờ diễn thì `NEEDS_REFUND`, không bán ghế. Đơn còn `PENDING` (khách trả trong hạn) vẫn được bán dù show vừa bắt đầu, vì ghế đang giữ cho khách. Nhờ #93, trường hợp này trễ tối đa khoảng 11 phút | — |
| 121 | ⚠️ Khách không được báo khi đơn rơi vào `NEEDS_REVIEW`, `NEEDS_REFUND` hoặc `EXPIRED` | Khách đã chuyển tiền mà không nhận được email nào | Thêm sự kiện outbox để gửi email báo "đang xử lý hoàn tiền" |

## 10. Đối soát (`reconcile_payments`, chạy mỗi 60 giây)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 122 | Webhook bị mất nhưng SePay có giao dịch | ✅ Đối soát tìm thấy và xác nhận đơn (cần token) | — |
| 123 | Ngân hàng báo chậm | ✅ Gia hạn 3 lần × 2 phút | — |
| 124 | Sau 3 lần gia hạn vẫn chưa có tiền | ✅ Đơn `EXPIRED`, nhả ghế | — |
| 125 | Không có `SEPAY_API_TOKEN` (môi trường dev) | ✅ Chỉ gia hạn rồi cho hết hạn, ghi cảnh báo vào log | — |
| 126 | Đối soát tìm thấy nhiều giao dịch cho cùng một mã | ✅ Ghi nhận tất cả: giao dịch đầu thanh toán đơn, các giao dịch sau được gắn cờ | — |
| 127 | API SePay lỗi, timeout hoặc token sai hay bị thu hồi | ✅ (đã sửa) Ghi lỗi vào log và coi như chưa thấy giao dịch. Hold vẫn dùng hết 3 lần gia hạn rồi hết hạn, ghế được nhả. Tiền về sau đó đi theo luồng chuyển khoản muộn | ⚠️ Còn lại: nếu webhook **cũng** mất trong lúc API lỗi thì giao dịch không được ghi tự động, admin phải đối chiếu trên SePay. Nên thêm cảnh báo khi API lỗi nhiều lần liên tiếp |
| 128 | ⚠️ Nhiều giao dịch trong khoảng thời gian tra cứu | Không phân trang và không truyền `limit`, nên có thể bỏ sót giao dịch | Truyền `limit` và lặp qua các trang |
| 129 | ⚠️ Mã giao dịch của webhook khác mã giao dịch của API | Một giao dịch bị ghi hai lần, thành ra `DUPLICATE_PAYMENT` giả | **Chưa kiểm chứng.** Cần thử với API v1 bằng token Live |
| 130 | Nhiều worker chạy cùng lúc | ✅ Mọi lệnh ghi đều có điều kiện | — |

## 11. Admin xử lý đơn và giao dịch bị gắn cờ

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 131 | Xem đơn `NEEDS_REVIEW` hoặc `NEEDS_REFUND`, kèm `amount_received` | ✅ (đã test thật) | — |
| 132 | Hoàn tiền, hoặc đóng đơn kèm ghi chú | ✅ Xử lý lần 2 nhận 409 | — |
| 133 | Xem và đóng giao dịch `UNMATCHED` hoặc `DUPLICATE_PAYMENT` | ✅ (đã test thật) | — |
| 134 | **Khách gõ sai mã, admin biết đơn nào là đúng** | ✅ (đã sửa) `POST /admin/payments/{id}/apply {order_id, note}` gắn giao dịch `UNMATCHED` vào đơn rồi xử lý như webhook: đủ tiền thì `PAID` và phát vé, dư thì `OVERPAID`, đơn đã hết hạn thì đi theo luồng chuyển muộn. Hai admin cùng gắn thì chỉ một người thành công | — |
| 135 | ⚠️ Khách chuyển thiếu 1.000 đ, admin muốn chấp nhận | Không làm được, vì ghế đã nhả và không có nút "chấp nhận" | Thêm thao tác chấp nhận nếu ghế còn trống |
| 136 | ⚠️ Hoàn tiền | Chỉ ghi trạng thái. Admin phải tự chuyển khoản và tự hỏi khách số tài khoản | SePay chỉ đọc giao dịch tiền vào, không chuyển tiền ra. Muốn tự động cần cổng thanh toán có API hoàn tiền |

## 12. Phát vé và gửi email (outbox)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 137 | Đơn vừa `PAID` | ✅ Vé được phát trong khoảng 2 giây, email có QR theo sau | — |
| 138 | Worker sập giữa chừng khi phát vé | ✅ Chạy lại không tạo trùng vé | — |
| 139 | SMTP lỗi | ✅ Thử lại sau 2, 4, … 512 giây (khoảng 17 phút, tổng 10 lần), sau đó đánh dấu `failed_at` | — |
| 140 | ⚠️ Email thất bại vĩnh viễn (`failed_at`) | Không có ai được báo và không có nút gửi lại. Khách vẫn xem được vé trong `/me/tickets` | Thêm cảnh báo và API admin để gửi lại email |
| 141 | ⚠️ Worker sập sau khi gửi email nhưng trước khi lưu | Khách nhận email hai lần | Chấp nhận, vì nhận trùng còn hơn mất email |
| 142 | ⚠️ Email bị trả về (sai địa chỉ, hộp thư đầy) | Không phát hiện được | Dùng nhà cung cấp email có webhook báo trả về |
| 143 | ⚠️ **Worker không chạy** | Đơn `PAID` không có vé và không có email. Đơn `PAYING` không hết hạn. Ghế của khách khác không được nhả | Giám sát tiến trình worker (systemd hoặc Docker restart) và cảnh báo khi outbox tồn đọng |

## 13. Xem đơn và vé của khách

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 144 | Xem đơn hoặc vé của mình | ✅ Phân trang. Chỉ hiện vé của đơn `PAID` | — |
| 145 | Xem đơn của người khác | ✅ 404 | — |
| 146 | Đơn `PAID` nhưng chưa có vé (worker chậm) | ✅ `tickets: []`, frontend nên tải lại sau vài giây | — |

## 14. Soát vé (`POST /check-ins`)

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 147 | Quét vé hợp lệ | ✅ `valid: true` kèm ghế và hạng vé | — |
| 148 | Quét lại vé đã vào | ✅ `valid: false`, `ALREADY_CHECKED_IN`, kèm giờ vào lần đầu | — |
| 149 | Hai cổng quét cùng một vé cùng lúc | ✅ Chỉ một cổng nhận `valid: true` | — |
| 150 | Mã vé không tồn tại | ✅ 404 | — |
| 151 | Vé của sự kiện organizer khác | ✅ 403 | — |
| 152 | Vé show thứ Sáu đem đi quét ở show thứ Bảy (cùng sự kiện) | ✅ (đã sửa) Cổng bắt buộc gửi `show_id`. Vé của show khác nhận `valid: false`, `WRONG_SHOW` và vẫn chưa bị dùng | — |
| 153 | ⚠️ Khách chụp màn hình vé gửi người khác | Ai quét trước thì vào trước, người sau bị từ chối | Mã QR đổi theo thời gian, hoặc kiểm tra giấy tờ tuỳ thân |
| 154 | ⚠️ Nhân viên soát vé phải đăng nhập bằng tài khoản organizer | Phải chia sẻ mật khẩu organizer | Thêm role `staff` gắn với từng sự kiện |
| 155 | ⚠️ Cổng soát vé mất mạng | Không soát được vé | Ứng dụng soát vé tải trước danh sách mã, đồng bộ lại sau |

## 15. Hạ tầng

| # | Tình huống | Code hiện tại | Hướng giải quyết |
|---|---|---|---|
| 156 | Lỗi không lường trước | ✅ 500 `INTERNAL_ERROR`, không lộ chi tiết, traceback nằm trong log | — |
| 157 | DB hoặc Redis sập | ✅ `/health/ready` trả 503 | — |
| 158 | Redis sập | ✅ Cache và giới hạn tần suất bị bỏ qua, hàng chờ ảo trả 503. `/health/ready` trả 503 vì Redis giờ đã thật sự được dùng | — |
| 159 | Thiếu `JWT_SECRET`, hoặc production thiếu cấu hình SePay | ✅ App không khởi động | — |

---

## Thứ tự đề xuất để xử lý các mục ⚠️

**Ảnh hưởng tới tiền hoặc vé, nên làm trước:**
1. ~~**#127:** API SePay lỗi khiến ghế bị giữ vô thời hạn.~~ Đã sửa.
2. ~~**#152:** Vé show này soát được ở show khác cùng sự kiện.~~ Đã sửa.
3. ~~**#112, #113:** Chuyển dư mất ghế, chuyển bù phải hoàn hai lần.~~ Đã sửa.
4. ~~**#134:** Admin không gắn được giao dịch sai mã vào đơn.~~ Đã sửa.
5. ~~**#120, #93:** Bán vé cho show đã diễn.~~ Đã sửa.
6. ~~**#108:** Không kiểm tra tài khoản nhận tiền.~~ Đã sửa.
7. ~~**#106:** Ngân hàng chèn dấu cách vào mã thanh toán.~~ Đã sửa.

**Trải nghiệm người dùng:** #80 (đổi ghế sau khi checkout), #121 (báo khách khi đơn có vấn đề), #24 (đổi role làm mất quyền xem vé), #140 và #143 (email và worker không có giám sát).

**Bảo mật và vận hành:** #8 và #11 (giới hạn tần suất), #17 (thu hồi token), #83 (bot giữ chỗ, Phase F), #43 (giới hạn kích thước body).
