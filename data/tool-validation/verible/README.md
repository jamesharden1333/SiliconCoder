# Verible workload

固定使用 Verible `v0.0-4148-g1ea007ec`。输入是包含 `.v`、`.sv`、`.vh` 或 `.svh` 的工程目录；依次执行语法解析和无风格规则的 lint，适合判断生成代码是否能被 Verible 正确解析，不判断综合结果或功能正确性。

```bash
docker build --platform linux/amd64 -f verible/Dockerfile -t local/verible-workload:v0.0-4148-g1ea007ec .
VERIBLE_WORKLOAD_IMAGE=local/verible-workload:v0.0-4148-g1ea007ec ./verible/validate.sh verible/examples/basic
./verible/ci.sh local/verible-workload:v0.0-4148-g1ea007ec
```
