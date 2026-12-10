library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library vunit_lib;
context vunit_lib.vunit_context;

entity tb_counter is
  generic (runner_cfg : string);
end entity;

architecture testbench of tb_counter is
  signal clk   : std_logic := '0';
  signal reset : std_logic := '1';
  signal count : unsigned(3 downto 0);
begin
  clk <= not clk after 5 ns;
  dut : entity work.counter
    port map (clk => clk, reset => reset, count => count);

  main : process
  begin
    test_runner_setup(runner, runner_cfg);
    while test_suite loop
      if run("counts after reset") then
        wait until rising_edge(clk);
        reset <= '0';
        wait until rising_edge(clk);
        wait for 1 ns;
        check_equal(count, to_unsigned(1, count'length));
        wait until rising_edge(clk);
        wait for 1 ns;
        check_equal(count, to_unsigned(2, count'length));
      end if;
    end loop;
    test_runner_cleanup(runner);
    wait;
  end process;
end architecture;
