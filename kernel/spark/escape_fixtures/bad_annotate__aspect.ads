package Bad with SPARK_Mode is
   function F return Integer with Annotate => (GNATprove, Intentional, "x", "y");
end Bad;
