# SymbiYosys workload

固定使用 SBY commit `b1a1e98cba941ec8433f8dc27f416cd7bb7f14be`、Yosys 0.67 和 Z3。输入工程必须且只能包含一个 `.sby` 文件；验证结果代表该 SBY job 成功，不等价于所有性质都已覆盖。

```bash
docker build --platform linux/amd64 -f symbiyosys/Dockerfile -t local/symbiyosys-workload:b1a1e98 .
SYMBIYOSYS_WORKLOAD_IMAGE=local/symbiyosys-workload:b1a1e98 ./symbiyosys/validate.sh symbiyosys/examples/basic
./symbiyosys/ci.sh local/symbiyosys-workload:b1a1e98
```
