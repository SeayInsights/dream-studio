package Bad with SPARK_Mode is
   procedure P;
   pragma Import (C, P, "p");
end Bad;
