with Event_Text;



package body Dsk_Abi with SPARK_Mode is


   ---------------------------------------------------------------------------
   --  C records to core records. Ok stays True only if every field relied on is in range.
   ---------------------------------------------------------------------------

   procedure Convert_Text (C : C_Text; T : out Event_Gate.Text; Ok : in out Boolean) is
   begin
      T := (Len => 0, Data => (others => ' '));
      if C.Len < 0 or else C.Len > Max_Text then
         Ok := False;
         return;
      end if;
      T.Len := Natural (C.Len);
      for I in 1 .. T.Len loop
         T.Data (I) := Character'Val (C.Data (I - 1));
      end loop;
   end Convert_Text;

   procedure Convert_Flag (F : U8; B : out Boolean; Ok : in out Boolean) is
   begin
      B := False;
      if F = 1 then
         B := True;
      elsif F /= 0 then
         Ok := False;
      end if;
   end Convert_Flag;

   procedure Convert_Entry (C : C_Entry; E : out Event_Gate.Entry_Type; Ok : in out Boolean) is
   begin
      E := (others => <>);
      Convert_Text (C.Key, E.Key, Ok);
      Convert_Text (C.Str, E.Str, Ok);
      case C.Kind is
         when 0 => E.Kind := Event_Gate.Null_Value;
         when 1 => E.Kind := Event_Gate.Bool_Value;
         when 2 => E.Kind := Event_Gate.Number_Value;
         when 3 => E.Kind := Event_Gate.String_Value;
         when 4 => E.Kind := Event_Gate.Array_Value;
         when 5 => E.Kind := Event_Gate.Object_Value;
         when others => Ok := False;
      end case;
      Convert_Flag (C.Flag, E.Flag, Ok);
      if C.Num'Valid then
         E.Num := Event_Gate.JSON_Number'Max
           (Event_Gate.JSON_Number'First,
            Event_Gate.JSON_Number'Min (Event_Gate.JSON_Number'Last, Long_Float (C.Num)));
      else
         Ok := False;   --  NaN or infinity: the edge clamps, the core never sees one
      end if;
   end Convert_Entry;

   procedure Convert_Object (C : C_Object; V : out Event_Gate.Object_View; Ok : in out Boolean) is
   begin
      V := (others => <>);
      if C.Count < 0 or else C.Count > Max_Entries then
         Ok := False;
         return;
      end if;
      V.Count := Natural (C.Count);
      for I in 1 .. V.Count loop
         Convert_Entry (C.Items (I), V.Items (I), Ok);
      end loop;
   end Convert_Object;

   ---------------------------------------------------------------------------
   --  Exported procedures
   ---------------------------------------------------------------------------

   procedure Validate (E : C_Event; Tx : C_Taxonomy; V : out C_Verdict) is
      Ev    : Event_Gate.Event;
      Tax   : Event_Gate.Taxonomy;
      Ok    : Boolean := True;
      Res   : Event_Gate.Verdict;
   begin
      V := (Rc => Rc_Bad_Input, State => St_Too_Large, Count => 0, Reasons => (others => 0));

      Convert_Object (E.Top, Ev.Top, Ok);
      Convert_Object (E.Trace, Ev.Trace, Ok);
      Convert_Object (E.Actor, Ev.Actor, Ok);
      Convert_Flag (E.Overflow, Ev.Overflow, Ok);

      if Tx.Count < 0 or else Tx.Count > Max_Types then
         return;
      end if;
      Tax.Count := Natural (Tx.Count);
      for I in 1 .. Tax.Count loop
         Convert_Text (Tx.Names (I), Tax.Names (I), Ok);
      end loop;

      if not Ok then
         return;
      end if;

      Res := Event_Gate.Validate (Ev, Tax);

      V.Rc := Rc_Ok;
      V.State := (case Res.State is
                     when Event_Gate.Accepted            => St_Accepted,
                     when Event_Gate.Refused             => St_Refused,
                     when Event_Gate.Unvalidatable_Input => St_Unvalidatable,
                     when Event_Gate.Too_Large           => St_Too_Large);
      V.Count := I32 (Res.Reasons.Count);
      for I in 1 .. Res.Reasons.Count loop
         V.Reasons (I) := I32 (Event_Gate.Rule'Pos (Res.Reasons.Items (I)));
      end loop;
   end Validate;

   procedure Route_Lookup (T : C_Route_Table; Name : C_Text; D : out C_Destinations) is
      Table : Event_Routes.Route_Table;
      Nm    : Event_Gate.Text;
      Ok    : Boolean := True;
   begin
      D := (Rc => Rc_Bad_Input, Registered => 0, Business => 1, Ai => 1);

      Convert_Text (Name, Nm, Ok);
      if T.Count < 0 or else T.Count > Max_Routes then
         return;
      end if;
      Table.Count := Natural (T.Count);
      for I in 1 .. Table.Count loop
         Convert_Text (T.Items (I).Name, Table.Items (I).Name, Ok);
         Convert_Flag (T.Items (I).Business, Table.Items (I).Business, Ok);
         Convert_Flag (T.Items (I).Ai, Table.Items (I).Ai, Ok);
      end loop;
      if not Ok then
         return;
      end if;

      declare
         R : constant Event_Routes.Destinations :=
           Event_Routes.Lookup (Table, Event_Gate.Image (Nm));
      begin
         D.Rc := Rc_Ok;
         D.Registered := (if R.Registered then 1 else 0);
         D.Business := (if R.Business then 1 else 0);
         D.Ai := (if R.Ai then 1 else 0);
      end;
   end Route_Lookup;


   procedure Uuid_Ok (S : C_Text; R : out C_Check) is
      T  : Event_Gate.Text;
      Ok : Boolean := True;
   begin
      R := (Rc => Rc_Bad_Input, Bit => 0);
      Convert_Text (S, T, Ok);
      if Ok then
         R := (Rc => Rc_Ok, Bit => (if Event_Text.Uuid_Ok (Event_Gate.Image (T)) then 1 else 0));
      end if;
   end Uuid_Ok;

   procedure Timestamp_Ok (S : C_Text; R : out C_Check) is
      T  : Event_Gate.Text;
      Ok : Boolean := True;
   begin
      R := (Rc => Rc_Bad_Input, Bit => 0);
      Convert_Text (S, T, Ok);
      if Ok then
         R := (Rc => Rc_Ok,
               Bit => (if Event_Text.Timestamp_Ok (Event_Gate.Image (T)) then 1 else 0));
      end if;
   end Timestamp_Ok;

   procedure Abi_Layout (Out_Array : out Layout_Array) is
   begin
      Out_Array := (0 => ABI_Version,
                    1 => I32 (C_Text'Object_Size / 8),
                    2 => I32 (C_Entry'Object_Size / 8),
                    3 => I32 (C_Object'Object_Size / 8),
                    4 => I32 (C_Event'Object_Size / 8),
                    5 => I32 (C_Taxonomy'Object_Size / 8),
                    6 => I32 (C_Verdict'Object_Size / 8),
                    7 => I32 (C_Route_Table'Object_Size / 8),
                    8 => I32 (C_Destinations'Object_Size / 8),
                    9 => Max_Rules);
   end Abi_Layout;

end Dsk_Abi;
