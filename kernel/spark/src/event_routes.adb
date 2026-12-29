package body Event_Routes with SPARK_Mode is

   function Lookup (T : Route_Table; Name : String) return Destinations is
   begin
      for I in 1 .. T.Count loop
         pragma Loop_Invariant
           (for all J in 1 .. I - 1 => not Event_Gate.Same (T.Items (J).Name, Name));
         if Event_Gate.Same (T.Items (I).Name, Name) then
            return (Registered => True,
                    Business   => T.Items (I).Business,
                    Ai         => T.Items (I).Ai);
         end if;
      end loop;
      return (Registered => False, Business => True, Ai => True);
   end Lookup;

end Event_Routes;
