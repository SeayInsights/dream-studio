package body Event_Gate with SPARK_Mode is

   function Find (V : Object_View; Key : String) return Natural is
   begin
      for I in 1 .. V.Count loop
         pragma Loop_Invariant
           (for all J in 1 .. I - 1 => not Same (V.Items (J).Key, Key));
         if Same (V.Items (I).Key, Key) then
            return I;
         end if;
      end loop;
      return 0;
   end Find;

   procedure Push (L : in out Rule_List; R : Rule) is
   begin
      L.Count := L.Count + 1;
      L.Items (L.Count) := R;
   end Push;

   function Validate (E : Event; Tx : Taxonomy) return Verdict is
      type Rule_Flags is array (Rule) of Boolean;

      --  Each rule evaluated once, so the loop below reasons about nine booleans and not
      --  about the nine rule bodies.
      Flags : constant Rule_Flags :=
        (Event_Type_Missing => Fails (E, Tx, Event_Type_Missing),
         Event_Type_Unknown => Fails (E, Tx, Event_Type_Unknown),
         Schema_Invalid     => Fails (E, Tx, Schema_Invalid),
         Event_Type_Format  => Fails (E, Tx, Event_Type_Format),
         Trace_Not_Object   => Fails (E, Tx, Trace_Not_Object),
         Trace_Empty        => Fails (E, Tx, Trace_Empty),
         Event_Id_Invalid   => Fails (E, Tx, Event_Id_Invalid),
         Timestamp_Invalid  => Fails (E, Tx, Timestamp_Invalid),
         Severity_Invalid   => Fails (E, Tx, Severity_Invalid));

      V : Verdict;
   begin
      pragma Assert (for all R in Rule => Flags (R) = Fails (E, Tx, R));
      pragma Assert (Rule'Pos (Rule'Last) + 1 = Max_Rules);

      if E.Overflow then
         V.State := Too_Large;
         return V;
      end if;

      if Unvalidatable (E) then
         V.State := Unvalidatable_Input;
         return V;
      end if;

      --  Every rule is evaluated in declaration order; a failing one is appended.
      for R in Rule loop
         pragma Loop_Invariant (V.Reasons.Count <= Rule'Pos (R));
         pragma Loop_Invariant (Increasing (V.Reasons));
         pragma Loop_Invariant
           (for all I in 1 .. V.Reasons.Count => V.Reasons.Items (I) < R);
         pragma Loop_Invariant
           (for all Q in Rule =>
              (if Q < R
               then Has_Reason (V.Reasons, Q) = Flags (Q)
               else not Has_Reason (V.Reasons, Q)));
         declare
            Failing : constant Boolean := Flags (R);
         begin
            if Failing then
               Push (V.Reasons, R);
            end if;
            pragma Assert (Has_Reason (V.Reasons, R) = Failing);
         end;
      end loop;

      pragma Assert (for all R in Rule => Has_Reason (V.Reasons, R) = Flags (R));
      pragma Assert (for all R in Rule => Has_Reason (V.Reasons, R) = Fails (E, Tx, R));
      if V.Reasons.Count = 0 then
         pragma Assert (for all R in Rule => not Fails (E, Tx, R));
         pragma Assert (not Fails (E, Tx, Event_Type_Missing));
         pragma Assert (not Fails (E, Tx, Event_Type_Unknown));
         pragma Assert (not Fails (E, Tx, Schema_Invalid));
         pragma Assert (Schema_Ok (E));
      end if;

      V.State := (if V.Reasons.Count = 0 then Accepted else Refused);
      return V;
   end Validate;

end Event_Gate;
