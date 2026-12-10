# slang workload

固定使用 slang `v11.0`。输入是包含 `.v` 或 `.sv` 的工程目录，执行完整的解析、类型检查和 elaboration。它比纯语法检查更容易发现端口、类型、参数和层次结构错误，但不执行仿真或综合。

```bash
docker build --platform linux/amd64 -f slang/Dockerfile -t local/slang-workload:v11.0 .
SLANG_WORKLOAD_IMAGE=local/slang-workload:v11.0 ./slang/validate.sh slang/examples/basic
./slang/ci.sh local/slang-workload:v11.0
```
