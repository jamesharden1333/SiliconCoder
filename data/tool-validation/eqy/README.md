# EQY workload

固定使用 EQY commit `3bee46be95fa148275f023abd524fb8358da0b17` 和 Yosys 0.67。输入工程必须且只能包含一个 `.eqy` 文件，用于比较 gold/gate 两个设计的形式等价性。

```bash
docker build --platform linux/amd64 -f eqy/Dockerfile -t local/eqy-workload:3bee46b .
EQY_WORKLOAD_IMAGE=local/eqy-workload:3bee46b ./eqy/validate.sh eqy/examples/basic
./eqy/ci.sh local/eqy-workload:3bee46b
```
