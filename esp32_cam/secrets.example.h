// Chép file này thành secrets.h (cùng thư mục) rồi điền thông tin thật. secrets.h không được đưa lên git.
#define WIFI_SSID "TEN_WIFI"
#define WIFI_PASS "MAT_KHAU_WIFI"
#define CAM_KEY "doi-khoa-nay-16ky-tu"   // >= 16 ký tự ngẫu nhiên, khớp "Khóa" trên trang Thiết bị. Dùng để KÝ HMAC
                                          // từng lệnh (không gửi qua mạng). "" = không kiểm tra (chỉ để thử)
