library ieee;
use ieee.std_logic_1164.all;

entity broken is
  port (clk : in std_logic)
end entity;

architecture rtl of broken is
begin
  this is not valid VHDL;
end architecture;
