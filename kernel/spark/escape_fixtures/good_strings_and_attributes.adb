package body Good with SPARK_Mode is
   function F (S : String) return Natural is (S'Length + Character'Pos ('-'));
   Dash : constant String := "a -- not a comment";
end Good;
