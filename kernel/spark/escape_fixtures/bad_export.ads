package Bad with SPARK_Mode is
   procedure P;
   pragma Export (C, P, "p");
end Bad;
