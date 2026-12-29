package body Bad with SPARK_Mode is
   procedure P is
   begin
      pragma
        Assume
          (1 = 2);
   end P;
end Bad;
