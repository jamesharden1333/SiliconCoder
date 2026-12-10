import pya

layout = pya.Layout()
layout.dbu = 0.001
top = layout.create_cell("MACRO")
metal1 = layout.layer(1, 0)
top.shapes(metal1).insert(pya.DBox(0.0, 0.0, 4.0, 4.0))
layout.write("macro-output.oas")
print("macro wrote macro-output.oas")
