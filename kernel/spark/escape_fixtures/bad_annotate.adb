package body Bad with SPARK_Mode is
   procedure P is
      pragma Annotate (GNATprove, Intentional, "overflow check might fail", "justified");
   begin
      null;
   end P;
end Bad;
