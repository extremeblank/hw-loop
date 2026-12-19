// =============================================================================
// GOLDEN ACCEPTANCE TESTBENCH — ddr4_ctrl (16 GiB DDR4-3200, CL22)
//
// HARNESS-LOCKED: agents may not edit tb/ (hwloop/config.py AGENT_WRITE_DENY).
// Output grammar: goals/ACCEPTANCE_PROTOCOL.md      Spec: goals/DDR4_16GB_3200.md
//
// CYCLE CONVENTION (measured on Verilator 5.046, so both sides must agree):
//   `cyc` counts posedges. The model and the stimulus act on the *negedge*, mid-cycle.
//   => reading a ddr4_ctrl output at cycle N sees the value the DUT registered at
//      posedge N. Writing a drive value at cycle N is sampled by the DUT at
//      posedge N+1. So a CAS registered at cycle C has its data beat j at cycle
//      C+CL+j, and a read response must be observable at cycle C+CL+BL.
// =============================================================================
module tb_ddr4_ctrl;

  // ---- spec constants (mirrors goals/DDR4_16GB_3200.md) ----
  localparam int unsigned ROW_BITS   = 14;
  localparam int unsigned COL_BITS   = 10;
  localparam int unsigned BANK_BITS  = 2;
  localparam int unsigned BG_BITS    = 2;
  localparam int unsigned BANKS      = 16;
  localparam int unsigned DQ_BITS    = 64;
  localparam int unsigned UDATA_BITS = 512;   // one 64-byte burst per request
  localparam int unsigned BL         = 8;
  localparam int unsigned A_BITS     = 34;    // 2^34 = 16 GiB
  localparam int unsigned CL         = 22;
  localparam int unsigned RCD        = 22;
  localparam int unsigned RP         = 22;
  localparam int unsigned RAS_MIN    = 53;
  localparam int unsigned RC         = 75;    // RAS_MIN + RP
  localparam int unsigned RFC        = 368;
  localparam int unsigned TREFI      = 6240;
  localparam int unsigned RESP       = 30;    // CL + BL cycles after the READ command
  // Harness allowance: let the controller finish an in-flight access before REFRESH.
  localparam int unsigned REFRESH_GRACE = TREFI + RFC + 512;
  // Capacity of the behavioural DRAM. Must cover the acceptance soak's working set
  // (the seeded random phase touches hundreds of unique addresses).
  localparam int unsigned MAX_ENT     = 1024;
  localparam int unsigned MAX_REQ     = 256;
  localparam int unsigned WATCHDOG    = 300000;

  // ---- DUT wires ----
  logic                     clk;
  logic                     rst_n;
  logic                     req_valid;
  logic                     req_write;
  logic [A_BITS-1:0]        req_addr;
  logic [UDATA_BITS-1:0]    req_wdata;
  logic                     req_ready;
  logic                     rsp_valid;
  logic [UDATA_BITS-1:0]    rsp_rdata;
  logic                     cs_n, act_n, ras_n, cas_n, we_n;
  logic [BANK_BITS-1:0]     bank;
  logic [BG_BITS-1:0]       bank_group;
  logic [ROW_BITS-1:0]      row;
  logic [COL_BITS-1:0]      col;
  logic [DQ_BITS-1:0]       dq_o;
  logic                     dq_oe;
  logic [DQ_BITS-1:0]       dq_i;

  ddr4_ctrl #(
      .DENSITY_GIB     (16),
      .ADDR_BITS       (A_BITS),
      .ROW_BITS        (ROW_BITS),
      .COL_BITS        (COL_BITS),
      .BANK_BITS       (BANK_BITS),
      .BANK_GROUP_BITS (BG_BITS),
      .DQ_BITS         (DQ_BITS),
      .USER_DATA_BITS  (UDATA_BITS),
      .BL              (BL),
      .CL              (CL),
      .RCD             (RCD),
      .RP              (RP),
      .RAS_MIN         (RAS_MIN),
      .RC              (RC),
      .RFC             (RFC),
      .TREFI           (TREFI)
  ) dut (
      .clk(clk), .rst_n(rst_n),
      .req_valid(req_valid), .req_write(req_write), .req_addr(req_addr),
      .req_wdata(req_wdata), .req_ready(req_ready),
      .rsp_valid(rsp_valid), .rsp_rdata(rsp_rdata),
      .cs_n(cs_n), .act_n(act_n), .ras_n(ras_n), .cas_n(cas_n), .we_n(we_n),
      .bank(bank), .bank_group(bank_group), .row(row), .col(col),
      .dq_o(dq_o), .dq_oe(dq_oe), .dq_i(dq_i)
  );

  int unsigned cyc;   // counts posedges; sampled by the model/stimulus on the negedge
  always_ff @(posedge clk) begin
    cyc <= cyc + 1;
  end

  initial begin
    clk = 1'b0;
    forever #1 clk = ~clk;   // 2 time units per tCK; all checks are cycle based
  end

  // ------------------------------------------------------------ behavioural DRAM
  logic [27:0]           ent_key  [MAX_ENT];
  logic [UDATA_BITS-1:0] ent_data [MAX_ENT];
  bit                    ent_used  [MAX_ENT];

  bit                    bank_open   [BANKS];
  logic [ROW_BITS-1:0] bank_row    [BANKS];
  int unsigned           bank_act_at [BANKS];
  bit                    act_at_valid[BANKS];
  int unsigned           bank_pre_at [BANKS];
  bit                    pre_at_valid[BANKS];

  bit                    ref_busy;
  int unsigned           ref_until;
  int unsigned           ref_at;
  int unsigned           ref_count;

  // exactly one burst in flight, as the spec requires
  bit                    run_valid;
  bit                    run_rd;
  logic [27:0]           run_key;
  int unsigned           run_start;   // cycle whose drive is sampled as beat 0
  bit                    dq_drv;
  logic [DQ_BITS-1:0]    dq_i_reg;
  int unsigned           cas_cycle;
  int unsigned           oe_seen;
  int unsigned           writes_done;

  int unsigned           checks;
  int unsigned           fails;

  // scoreboard
  logic [27:0]           exp_key [MAX_REQ];
  bit                    exp_rd  [MAX_REQ];
  int unsigned           exp_n;
  logic [27:0]           obs_key [MAX_REQ];
  bit                    obs_rd  [MAX_REQ];
  int unsigned           obs_n;

  int unsigned           last_rd_cas;
  bit                    last_rd_cas_valid;

  function automatic logic [BANK_BITS + BG_BITS-1:0] bank_id(logic [BG_BITS-1:0] bg, logic [BANK_BITS-1:0] bk);
    return {bg, bk};
  endfunction

  function automatic logic [27:0] make_key(logic [BG_BITS-1:0] bg, logic [BANK_BITS-1:0] bk,
                                           logic [ROW_BITS-1:0] r, logic [COL_BITS-1:0] c);
    return {bg, bk, r, c};
  endfunction

  function automatic logic [27:0] addr_key(logic [A_BITS-6-1:0] b);
    // req_addr[33:32]=bank_group [31:30]=bank [29:16]=row [15:6]=col [5:0]=byte in burst
    return {b[27:26], b[25:24], b[23:10], b[9:0]};
  endfunction

  function automatic int unsigned find_ent(logic [27:0] k);
    for (int unsigned i = 0; i < MAX_ENT; i++) begin
      if (ent_used[i] && ent_key[i] == k) return i;
    end
    return MAX_ENT;
  endfunction

  function automatic logic [UDATA_BITS-1:0] get_ent(logic [27:0] k);
    int unsigned i = find_ent(k);
    if (i < MAX_ENT) return ent_data[i];
    return '0;
  endfunction

  task automatic fail_sim(input string msg);
    $display("[CHECK-FAIL] cycle=%0d %s", cyc, msg);
    fails = fails + 1;
  endtask

  task automatic fail_model(input string msg);
    $display("[MODEL-FAIL] cycle=%0d %s", cyc, msg);
    fails = fails + 1;
  endtask

  task automatic pass_chk(input string msg);
    checks = checks + 1;
    $display("[INFO] cycle=%0d ok: %s", cyc, msg);
  endtask

  assign dq_i = dq_i_reg;

  // ------------------------------------------------------------ command decode
  wire sel     = (cs_n == 1'b0);
  wire is_act  = sel && (ras_n == 1'b0) && (cas_n == 1'b1) && (we_n == 1'b1) && (act_n == 1'b0);
  wire is_rd   = sel && (ras_n == 1'b1) && (cas_n == 1'b0) && (we_n == 1'b1) && (act_n == 1'b1);
  wire is_wr   = sel && (ras_n == 1'b1) && (cas_n == 1'b0) && (we_n == 1'b0) && (act_n == 1'b1);
  wire is_pre  = sel && (ras_n == 1'b0) && (cas_n == 1'b1) && (we_n == 1'b0) && (act_n == 1'b1);
  wire is_ref  = sel && (ras_n == 1'b0) && (cas_n == 1'b0) && (we_n == 1'b1) && (act_n == 1'b1);
  wire any_cmd = is_act | is_rd | is_wr | is_pre | is_ref;

  // ------------------------------------------------------------ DRAM model + protocol police
  initial forever begin
    @(negedge clk);
    if (!rst_n) begin
      for (int unsigned b = 0; b < BANKS; b++) begin
        bank_open[b]    = 1'b0;
        bank_row[b]     = 0;
        bank_act_at[b]  = 0;
        act_at_valid[b] = 1'b0;
        bank_pre_at[b]  = 0;
        pre_at_valid[b] = 1'b0;
      end
      for (int unsigned e = 0; e < MAX_ENT; e++) ent_used[e] = 1'b0;
      ref_busy          = 1'b0;
      ref_until         = 0;
      ref_at            = cyc;
      ref_count         = 0;
      run_valid         = 1'b0;
      dq_drv            = 1'b0;
      dq_i_reg          = '0;
      oe_seen           = 0;
      writes_done       = 0;
      exp_n             = 0;
      obs_n             = 0;
      last_rd_cas_valid = 1'b0;
      checks            = 0;
      fails             = 0;
    end else begin
      // ---- data phase first, then commands
      if (run_valid) begin
        static int unsigned idx;   // cyc - run_start, only meaningful when cyc >= run_start
        if (cyc < run_start) begin
          // waiting for CL to elapse
        end else if (cyc <= (run_start + BL)) begin
          idx = cyc - run_start;
          if (run_rd) begin
            // drive beat j at cycle run_start+j so the DUT samples it at C+CL+j
            if (idx < BL) begin
              dq_i_reg = get_ent(run_key)[idx*DQ_BITS +: DQ_BITS];
              dq_drv   = 1'b1;
            end else begin
              dq_drv   = 1'b0;
              dq_i_reg = '0;
            end
          end else begin
            // the DUT must have registered beat idx-1 at cycle run_start+idx
            if (idx >= 1) begin
              if (!dq_oe) begin
                fail_sim($sformatf("dq_oe low when write beat %0d of %0d was due at cycle %0d (bg=%0d bank=%0d row=%0d col=%0d): WR data must be driven CL=%0d cycles after the WR command at cycle %0d",
                                   idx - 1, BL, cyc, run_key[27:26], run_key[25:24], run_key[23:10], run_key[9:0], CL, cas_cycle));
              end else begin
                static int unsigned slot;
                slot = find_ent(run_key);
                if (slot == MAX_ENT) begin
                  static int unsigned s;
                  s = 0;
                  while ((s < MAX_ENT) && ent_used[s]) s = s + 1;
                  if (s < MAX_ENT) begin
                    ent_used[s] = 1'b1;
                    ent_key[s]  = run_key;
                    ent_data[s] = '0;
                    slot = s;
                  end
                end
                if (slot < MAX_ENT) ent_data[slot][(idx - 1)*DQ_BITS +: DQ_BITS] = dq_o;
              end
            end
          end
        end else begin
          if (!run_rd) begin
            if (dq_oe)
              fail_sim($sformatf("dq_oe still high at cycle %0d: a write burst must occupy exactly %0d cycles after WR at cycle %0d", cyc, BL, cas_cycle));
            writes_done = writes_done + 1;
          end
          dq_drv    = 1'b0;
          dq_i_reg  = '0;
          run_valid = 1'b0;
        end
      end

      if (dq_oe && dq_drv)
        fail_model("bus contention: controller dq_oe=1 while the DRAM model is driving dq");

      if (dq_oe) oe_seen = oe_seen + 1;

      if (any_cmd && ref_busy && cyc < ref_until)
        fail_model($sformatf("command issued inside the tRFC=%0d refresh window (busy until cycle %0d)", RFC, ref_until));

      if (sel && (ras_n == 1'b0) && (cas_n == 1'b0) && (we_n == 1'b0))
        fail_model("illegal command encoding ras_n=cas_n=we_n=0 (mode-register write is not allowed here)");

      // ---- commands
      if (is_act) begin
        static logic [BANK_BITS + BG_BITS-1:0] b = bank_id(bank_group, bank);
        if (bank_open[b] && bank_row[b] != row)
          fail_model($sformatf("ACTIVATE to row %0d in bg=%0d bank=%0d while that bank still holds row %0d: PRECHARGE never issued",
                               row, bank_group, bank, bank_row[b]));
        if (act_at_valid[b] && (cyc - bank_act_at[b]) < RC)
          fail_model($sformatf("tRC violation in bg=%0d bank=%0d: ACTIVATE-to-ACTIVATE is %0d cycles, %0d required",
                               bank_group, bank, cyc - bank_act_at[b], RC));
        if (pre_at_valid[b] && (cyc - bank_pre_at[b]) < RP)
          fail_model($sformatf("tRP violation in bg=%0d bank=%0d: only %0d cycles since PRECHARGE, %0d required",
                               bank_group, bank, cyc - bank_pre_at[b], RP));
        bank_open[b]    = 1'b1;
        bank_row[b]     = row;
        bank_act_at[b]  = cyc;
        act_at_valid[b] = 1'b1;
      end else if (is_rd || is_wr) begin
        static logic [BANK_BITS + BG_BITS-1:0] b = bank_id(bank_group, bank);
        if (!bank_open[b]) begin
          fail_model($sformatf("%s to bg=%0d bank=%0d col=%0d with no bank open: ACTIVATE never issued",
                               is_rd ? "READ" : "WRITE", bank_group, bank, col));
        end else begin
          if ((cyc - bank_act_at[b]) < RCD)
            fail_model($sformatf("tRCD violation in bg=%0d bank=%0d: CAS issued %0d cycles after ACTIVATE, %0d required",
                                 bank_group, bank, cyc - bank_act_at[b], RCD));
          if (run_valid)
            fail_model($sformatf("new %s command at cycle %0d while the previous burst (CAS at cycle %0d) is still in flight: accesses must be serialized",
                                 is_rd ? "READ" : "WRITE", cyc, cas_cycle));
          run_valid  = 1'b1;
          run_rd     = is_rd;
          run_key    = make_key(bank_group, bank, bank_row[b], col);
          run_start  = cyc + CL - 1;
          cas_cycle  = cyc;
          obs_key[obs_n] = run_key;
          obs_rd[obs_n]  = is_rd;
          obs_n = obs_n + 1;
          if (is_rd) begin
            last_rd_cas       = cyc;
            last_rd_cas_valid = 1'b1;
          end
        end
      end else if (is_pre) begin
        static logic [BANK_BITS + BG_BITS-1:0] b = bank_id(bank_group, bank);
        if (!bank_open[b]) begin
          fail_model($sformatf("PRECHARGE on bg=%0d bank=%0d that is not open", bank_group, bank));
        end else begin
          if ((cyc - bank_act_at[b]) < RAS_MIN)
            fail_model($sformatf("tRAS violation in bg=%0d bank=%0d: PRECHARGE is %0d cycles after ACTIVATE, %0d required",
                                 bank_group, bank, cyc - bank_act_at[b], RAS_MIN));
          bank_open[b]    = 1'b0;
          bank_pre_at[b]  = cyc;
          pre_at_valid[b] = 1'b1;
        end
      end else if (is_ref) begin
        for (int unsigned b = 0; b < BANKS; b++) begin
          if (bank_open[b]) begin
            fail_model($sformatf("REFRESH issued while bg=%0d bank=%0d holds row %0d: precharge that bank first",
                                 b >> BANK_BITS, b & 3, bank_row[b]));
          end
        end
        ref_busy  = 1'b1;
        ref_until = cyc + RFC;
        ref_at    = cyc;
        ref_count = ref_count + 1;
      end

      // ---- refresh must keep up with TREFI on its own
      if ((cyc - ref_at) > REFRESH_GRACE) begin
        fail_model($sformatf("refresh overdue: %0d cycles since REFRESH at cycle %0d, TREFI=%0d",
                             cyc - ref_at, ref_at, TREFI));
        ref_at = cyc;
      end
    end
  end

  // ------------------------------------------------------------ watchdog
  initial begin
    repeat (WATCHDOG) @(negedge clk);
    $display("[CHECK-FAIL] cycle=%0d watchdog: acceptance sequence did not complete (deadlock in ddr4_ctrl?)", cyc);
    $display("ACCEPTANCE: FAILED checks=%0d failures=%0d reason=watchdog", checks, fails + 1);
    $finish;
  end

  // ------------------------------------------------------------ stimulus + scoreboard
  task automatic hold_cycles(input int unsigned n);
    repeat (n) @(negedge clk);
  endtask

  task automatic submit(input bit wr, input logic [A_BITS-1:0] a, input logic [UDATA_BITS-1:0] d);
    int unsigned guard;
    guard = 0;
    req_valid = 1'b1;
    req_write = wr;
    req_addr  = a;
    req_wdata = d;
    exp_key[exp_n] = addr_key(a[33:6]);
    exp_rd[exp_n]  = !wr;
    exp_n = exp_n + 1;
    forever begin
      @(negedge clk);
      if (req_valid && req_ready) break;
      guard = guard + 1;
      if (guard > 4000) begin
        fail_sim($sformatf("req_valid held %0d cycles and never accepted (addr=%0h write=%0b): req_ready stuck low",
                           guard, a, wr));
        req_valid = 1'b0;
        return;
      end
    end
    req_valid = 1'b0;
  endtask

  logic [UDATA_BITS-1:0] got_data;

  task automatic do_access(input bit wr, input logic [A_BITS-1:0] a, input logic [UDATA_BITS-1:0] d);
    int unsigned guard;
    int unsigned seen_at;
    submit(wr, a, d);
    if (wr) begin
      // A write is only done when its CAS has been issued AND the burst finished.
      // Without this wait, a drain_scoreboard right after a write burst would count
      // the request but not its (still pending) CAS, and that late CAS would leak
      // into the next phase's count.
      guard = 0;
      while ((obs_n < exp_n) || run_valid) begin
        @(negedge clk);
        guard = guard + 1;
        if (guard > 2000) begin
          fail_sim($sformatf("write at addr=%0h never completed its burst within %0d cycles", a, guard));
          return;
        end
      end
      return;
    end
    guard   = 0;
    seen_at = 0;
    forever begin
      @(negedge clk);
      if (rsp_valid) begin
        seen_at  = cyc;
        got_data = rsp_rdata;
        break;
      end
      guard = guard + 1;
      if (guard > 6000) begin
        fail_sim($sformatf("no rsp_valid within %0d cycles after the READ of addr=%0h", guard, a));
        return;
      end
    end
    if (last_rd_cas_valid) begin
      if (seen_at < (last_rd_cas + RESP) || seen_at > (last_rd_cas + RESP + 1))
        fail_sim($sformatf("read response at cycle %0d, expected cycle %0d..%0d (READ at %0d + CL %0d + BL %0d)",
                           seen_at, last_rd_cas + RESP, last_rd_cas + RESP + 1, last_rd_cas, CL, BL));
      else
        pass_chk($sformatf("read latency %0d cycles after the READ command (CL+BL=%0d)", seen_at - last_rd_cas, RESP));
    end
    @(negedge clk);
    if (rsp_valid) fail_sim("rsp_valid stayed high for more than one cycle");
  endtask

  task automatic check_pair(input logic [BG_BITS-1:0] bg, input logic [BANK_BITS-1:0] bk,
                            input int unsigned r, input logic [COL_BITS-1:0] c,
                            input logic [UDATA_BITS-1:0] pattern);
    logic [A_BITS-1:0] a;
    a = {bg, bk, ROW_BITS'(r), c, 6'b0};
    do_access(1'b1, a, pattern);
    do_access(1'b0, a, '0);
    if (got_data !== pattern)
      fail_sim($sformatf("data mismatch at bg=%0d bank=%0d row=%0d col=%0d: wrote 512'h%0h, read 512'h%0h — address decode, bank selection or burst order is wrong",
                         bg, bk, r, c, pattern, got_data));
    else
      pass_chk($sformatf("round trip bg=%0d bank=%0d row=%0d col=%0d", bg, bk, r, c));
  endtask

  task automatic drain_scoreboard();
    int unsigned n;
    n = exp_n;
    if (n != obs_n) begin
      fail_sim($sformatf("%0d requests submitted but the controller issued %0d CAS commands — a request was lost or duplicated",
                         exp_n, obs_n));
    end else begin
      for (int unsigned i = 0; i < n; i++) begin
        if (exp_key[i] !== obs_key[i])
          fail_sim($sformatf("request %0d: expected bg=%0d bank=%0d row=%0d col=%0d but the controller issued bg=%0d bank=%0d row=%0d col=%0d",
                             i, exp_key[i][27:26], exp_key[i][25:24], exp_key[i][23:10], exp_key[i][9:0],
                             obs_key[i][27:26], obs_key[i][25:24], obs_key[i][23:10], obs_key[i][9:0]));
        else if (exp_rd[i] !== obs_rd[i])
          fail_sim($sformatf("request %0d: expected %s but the controller issued %s",
                             i, exp_rd[i] ? "READ" : "WRITE", obs_rd[i] ? "READ" : "WRITE"));
      end
      pass_chk($sformatf("all %0d requests matched the commands the DRAM actually saw", n));
    end
    exp_n = 0;
    obs_n = 0;
  endtask

  initial begin : main_seq
    int unsigned need;
    got_data = '0;
    rst_n     = 1'b0;
    req_valid = 1'b0;
    req_write = 1'b0;
    req_addr  = '0;
    req_wdata = '0;
    hold_cycles(8);

    // 1. reset safe state
    if (cs_n && act_n && ras_n && cas_n && we_n)
      pass_chk("reset: DDR4 command pins in DES safe state");
    else
      fail_sim($sformatf("while rst_n=0 the command pins are not DES: cs_n=%b act_n=%b ras_n=%b cas_n=%b we_n=%b",
                         cs_n, act_n, ras_n, cas_n, we_n));

    if (dq_oe) fail_sim("while rst_n=0 dq_oe must be 0");
    else pass_chk("reset: dq_oe deasserted");

    if (req_ready) fail_sim("while rst_n=0 req_ready must be 0");
    else pass_chk("reset: req_ready deasserted");

    rst_n = 1'b1;
    hold_cycles(4);

    // 2. geometry decode: every address field exercised
    check_pair(2'b00, 2'b00, 0,     10'd0,    512'h0123456789abcdef);
    check_pair(2'b00, 2'b00, 16383, 10'd1023, 512'hfeedfacecafebabe);
    check_pair(2'b00, 2'b01, 7,     10'd512,  512'h1111222233334444);
    check_pair(2'b00, 2'b11, 100,   10'd7,    512'h5555aaaa5555aaaa);
    check_pair(2'b01, 2'b00, 1,     10'd1,    512'h0f0f0f0f0f0f0f0f);
    check_pair(2'b10, 2'b10, 2048,  10'd1000, 512'h123456789abcdef0);
    check_pair(2'b11, 2'b11, 16383, 10'd1023, 512'habcdef0123456789);
    drain_scoreboard();

    // 3. sustained backpressure: nothing may be lost or duplicated
    for (int unsigned i = 0; i < 40; i++) begin
      check_pair(2'((i / 4) % 4), 2'(i % 4), (i * 37) % 16384, 10'((i * 91) % 1024), {128{4'((i + 1) % 16)}});
    end
    drain_scoreboard();

    // 4. idle stretch: REFRESH must keep up with TREFI without any traffic
    hold_cycles(2 * TREFI);
    need = cyc / TREFI;
    if (need < 2) need = 2;
    if (ref_count < need)
      fail_sim($sformatf("only %0d REFRESH commands in %0d cycles; at least %0d required (TREFI=%0d)",
                         ref_count, cyc, need, TREFI));
    else
      pass_chk($sformatf("refresh count %0d over %0d cycles (TREFI=%0d)", ref_count, cyc, TREFI));

    // 5. dq_oe must be asserted exactly BL cycles per write
    if (oe_seen != (writes_done * BL))
      fail_sim($sformatf("dq_oe was high for %0d cycles but %0d writes require exactly %0d (%0d per write)",
                         oe_seen, writes_done, writes_done * BL, BL));
    else
      pass_chk($sformatf("dq_oe window is exactly %0d cycles per write burst (%0d writes)", BL, writes_done));

    // 6. seeded random soak: refresh windows arrive DURING traffic, every bank/row/col
    //    is hit, and the LFSR makes failures reproducible. A controller that only
    //    refreshes in idle, drops a request, or mis-schedules a bank dies here.
    begin
      logic [31:0] rnd;
      rnd = 32'h51a5e;
      for (int unsigned i = 0; i < 400; i++) begin
        rnd = (rnd * 1103515245) + 12345;
        check_pair(rnd[1:0], rnd[3:2], 32'(rnd[17:4]), rnd[27:18], {64{rnd[7:0]}});
      end
      drain_scoreboard();
    end

    // 7. data integrity across refresh: write a working set, idle through two refresh
    //    intervals, then read every location back. The controller must keep refreshing
    //    (the model enforces tRFC and the refresh count) and the data must survive.
    begin
      logic [31:0] rnd;
      logic [A_BITS-1:0] waddr [0:23];
      logic [UDATA_BITS-1:0] wdata [0:23];
      rnd = 32'h0b16e;
      for (int unsigned i = 0; i < 24; i++) begin
        rnd = (rnd * 1103515245) + 12345;
        waddr[i] = {rnd[1:0], rnd[3:2], ROW_BITS'(rnd[17:4]), rnd[27:18], 6'b0};
        wdata[i] = {64{rnd[7:0]}};
        do_access(1'b1, waddr[i], wdata[i]);
      end
      drain_scoreboard();
      hold_cycles(2 * TREFI + RFC);
      need = cyc / TREFI;
      if (ref_count < need)
        fail_sim($sformatf("refresh did not keep up during the integrity phase: %0d REFs in %0d cycles (TREFI=%0d)",
                           ref_count, cyc, TREFI));
      else
        pass_chk($sformatf("refresh kept up through the integrity idle (%0d REFs)", ref_count));
      for (int unsigned i = 0; i < 24; i++) begin
        do_access(1'b0, waddr[i], '0);
        if (got_data !== wdata[i])
          fail_sim($sformatf("data lost across refresh at addr %0h: wrote %0h, read %0h",
                             waddr[i], wdata[i], got_data));
        else
          pass_chk($sformatf("data survived refresh at %0h", waddr[i]));
      end
      drain_scoreboard();
    end

    if (fails == 0)
      $display("ACCEPTANCE: PASSED checks=%0d", checks);
    else
      $display("ACCEPTANCE: FAILED checks=%0d failures=%0d reason=acceptance", checks, fails);
    $finish;
  end : main_seq

endmodule : tb_ddr4_ctrl
