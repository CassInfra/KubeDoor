# 测试专用的自签证书

`cert.pem` / `key.pem` 是 `test_runner.py` 里本地起一个 HTTPS 服务用的自签证书（CN=kd.example.com，客户端不信任它，
用来得到真实的「证书验证失败」）。只给测试用，不是任何环境的凭据；过期后重新生成：

```sh
openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem -days 3650 \
  -subj "/CN=kd.example.com" -addext "subjectAltName=DNS:kd.example.com"
```
