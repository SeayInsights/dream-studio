--  Event_Routes: where an accepted event is written (routes.rs, as a pure lookup).
--
--  The route table maps a registered event type to the canonical stores it is written to:
--  business, ai, both, or neither (raw only). An UNREGISTERED type goes to both, the "safe
--  over-record default" the Python registry documents.
--
--  PROPERTIES
--   R1  Total: Lookup answers for every table and every name; it cannot raise.
--   R2  A registered name (first matching entry) gets exactly the destinations of that entry.
--   R3  An unregistered name gets both destinations and is reported as unregistered, so a
--       missing table entry can only ever over-record, never drop an event.

with Event_Gate;

package Event_Routes with SPARK_Mode, Preelaborate is

   Max_Routes : constant := 512;

   type Route_Entry is record
      Name     : Event_Gate.Text;
      Business : Boolean := False;
      Ai       : Boolean := False;
   end record;

   type Route_Array is array (1 .. Max_Routes) of Route_Entry;

   type Route_Table is record
      Count : Natural range 0 .. Max_Routes := 0;
      Items : Route_Array;
   end record;

   type Destinations is record
      Registered : Boolean;
      Business   : Boolean;
      Ai         : Boolean;
   end record;

   function Lookup (T : Route_Table; Name : String) return Destinations
   with Post =>
     (if Lookup'Result.Registered
      then (for some I in 1 .. T.Count =>
              Event_Gate.Same (T.Items (I).Name, Name)
              and then Lookup'Result.Business = T.Items (I).Business
              and then Lookup'Result.Ai = T.Items (I).Ai
              and then (for all J in 1 .. I - 1 => not Event_Gate.Same (T.Items (J).Name, Name)))
      else (for all I in 1 .. T.Count => not Event_Gate.Same (T.Items (I).Name, Name))
           and then Lookup'Result.Business
           and then Lookup'Result.Ai);

end Event_Routes;
