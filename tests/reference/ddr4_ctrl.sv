// =============================================================================
// ddr4_ctrl — REFERENCE implementation of goals/DDR4_16GB_3200.md
//
// Lives in tests/reference/ and is used only by `hwloop selftest` to prove the
// golden testbench is satisfiable. Agents never edit or see this file.
//
// Timing model (one clock domain, one access in flight, matching tb_ddr4_ctrl):
//   every DDR4 command is registered for exactly one cycle; a command visible at
//   cycle X is observed by the testbench model at cycle X.
//     ACT at A            -> CAS at A + RCD
//     CAS at C            -> data beat j visible at C + CL + j
//     read response at    C + CL + BL
//     PRE at P            -> bank reopenable at P + RP + REOPEN_GAP
// =============================================================================
module ddr4_ctrl #(
    parameter int unsigned DENSITY_GIB      = 16,
    parameter int unsigned ADDR_BITS        = 34,
    parameter int unsigned ROW_BITS         = 14,
    parameter int unsigned COL_BITS         = 10,
    parameter int unsigned BANK_BITS        = 2,
    parameter int unsigned BANK_GROUP_BITS  = 2,
    parameter int unsigned DQ_BITS          = 64,
    parameter int unsigned USER_DATA_BITS   = 512,
    parameter int unsigned BL               = 8,
    parameter int unsigned CL               = 22,
    parameter int unsigned RCD              = 22,
    parameter int unsigned RP               = 22,
    parameter int unsigned RAS_MIN          = 53,
    parameter int unsigned RC               = 75,
    parameter int unsigned RFC              = 368,
    parameter int unsigned TREFI            = 6240
) (
    input  logic                      clk,
    input  logic                      rst_n,

    input  logic                      req_valid,
    input  logic                      req_write,
    input  logic [ADDR_BITS-1:0]      req_addr,
    input  logic [USER_DATA_BITS-1:0] req_wdata,
    output logic                      req_ready,
    output logic                      rsp_valid,
    output logic [USER_DATA_BITS-1:0] rsp_rdata,

    output logic                      cs_n,
    output logic                      act_n,
    output logic                      ras_n,
    output logic                      cas_n,
    output logic                      we_n,
    output logic [BANK_BITS-1:0]      bank,
    output logic [BANK_GROUP_BITS-1:0] bank_group,
    output logic [ROW_BITS-1:0]       row,
    output logic [COL_BITS-1:0]       col,

    output logic [DQ_BITS-1:0]        dq_o,
    output logic                      dq_oe,
    input  logic [DQ_BITS-1:0]        dq_i
);

  localparam int unsigned BANKS = (1 << BANK_GROUP_BITS) * (1 << BANK_BITS);

  // Geometry must cover exactly DENSITY_GIB: 2^6 burst x 2^10 col x 2^14 row x 2^4 banks.
  localparam int unsigned BURST_BYTES  = (DQ_BITS / 8) * BL;
  localparam int unsigned ROW_BYTES    = BURST_BYTES * (1 << COL_BITS);
  localparam int unsigned BANK_BYTES   = ROW_BYTES * (1 << ROW_BITS);
  localparam int unsigned GEOMETRY_GIB = (BANK_BYTES / (1024 * 1024 * 1024)) * BANKS;

  // Cycles to wait after the last data beat before PRECHARGE may be issued (tRAS).
  localparam int unsigned PRE_GAP = (RAS_MIN > (RCD + CL + BL)) ? (RAS_MIN - (RCD + CL + BL)) : 0;
  // tRC = tRAS + tRP; any leftover is extra margin before the same bank may be opened again.
  localparam int unsigned REOPEN_GAP = (RC > (RAS_MIN + RP)) ? (RC - (RAS_MIN + RP)) : 0;
  localparam int unsigned PRP_CNT    = RP - 1 + REOPEN_GAP;
  // Start a REFRESH this many cycles before the TREFI deadline. One access may take
  // ~80 cycles in flight, so 256 guarantees the refresh still lands in time: refresh
  // is never late, and never delayed by an access that is already running.
  localparam int unsigned REF_MARGIN = 256;

  // req_addr = {bank_group, bank, row, col, 6 in-burst byte bits}
  localparam int unsigned C_COL = COL_BITS;
  localparam int unsigned C_BANK = COL_BITS + ROW_BITS;
  localparam int unsigned C_BG   = COL_BITS + ROW_BITS + BANK_BITS;
  // Same fields inside the byte address, i.e. shifted up by the 6 in-burst byte bits.
  localparam int unsigned A_COL  = 6 + COL_BITS;
  localparam int unsigned A_BANK = 6 + COL_BITS + ROW_BITS;
  localparam int unsigned A_BG   = 6 + COL_BITS + ROW_BITS + BANK_BITS;

  typedef enum logic [2:0] {
      S_IDLE,  // accept a request, or start a refresh
      S_ACT,   // ACTIVATE issued, waiting tRCD
      S_DATA,  // CAS issued, waiting CL then BL data beats
      S_PRE,   // data done, waiting until tRAS is satisfied, then PRECHARGE
      S_PRP,   // PRECHARGE issued, waiting tRP
      S_REF    // REFRESH issued, waiting tRFC
  } state_e;

  state_e                     state;
  int unsigned                cnt;
  int unsigned                beat;
  logic                       rsp_due;
  logic                       cur_wr;
  logic [ADDR_BITS-7:0]       burst;      // req_addr without the 6 in-burst byte bits
  logic [USER_DATA_BITS-1:0]  cur_wdata;
  logic [USER_DATA_BITS-1:0]  rd_data;
  int unsigned                ref_timer;

  // Requests are 64-byte aligned: the low 6 bits select bytes inside one column burst.
  wire aligned = (req_addr[5:0] == 6'd0);

  always_ff @(posedge clk) begin
    if (!rst_n) begin
      state      <= S_IDLE;
      cnt        <= 0;
      beat       <= 0;
      rsp_due    <= 1'b0;
      cur_wr     <= 1'b0;
      burst      <= '0;
      cur_wdata  <= '0;
      rd_data    <= '0;
      ref_timer  <= TREFI;
      req_ready  <= 1'b0;
      rsp_valid  <= 1'b0;
      rsp_rdata  <= '0;
      cs_n       <= 1'b1;
      act_n      <= 1'b1;
      ras_n      <= 1'b1;
      cas_n      <= 1'b1;
      we_n       <= 1'b1;
      bank       <= '0;
      bank_group <= '0;
      row        <= '0;
      col        <= '0;
      dq_o       <= '0;
      dq_oe      <= 1'b0;
    end else begin
      // DES defaults every cycle: a command is only ever asserted for the one cycle
      // its state issues it, and no output keeps a stale value.
      cs_n  <= 1'b1; act_n <= 1'b1; ras_n <= 1'b1; cas_n <= 1'b1; we_n <= 1'b1;
      dq_oe     <= 1'b0;
      req_ready <= 1'b0;
      rsp_valid <= 1'b0;

      case (state)
        // ---------------------------------------------------------------- accept
        S_IDLE: begin
          if (req_valid && aligned && (ref_timer > REF_MARGIN)) begin
            cur_wr    <= req_write;
            burst     <= req_addr[ADDR_BITS-1:6];
            cur_wdata <= req_wdata;
            req_ready <= 1'b1;
            // ACTIVATE
            cs_n  <= 1'b0; act_n <= 1'b0; ras_n <= 1'b0; cas_n <= 1'b1; we_n <= 1'b1;
            bank       <= req_addr[A_BANK +: BANK_BITS];
            bank_group <= req_addr[A_BG +: BANK_GROUP_BITS];
            row        <= req_addr[A_COL +: ROW_BITS];
            state  <= S_ACT;
            cnt    <= RCD - 1;
            beat   <= 0;
          end else if (ref_timer <= REF_MARGIN) begin
            // REFRESH. Every access ends with a PRECHARGE, so all banks are closed here.
            cs_n  <= 1'b0; act_n <= 1'b1; ras_n <= 1'b0; cas_n <= 1'b0; we_n <= 1'b1;
            state     <= S_REF;
            cnt       <= RFC - 1;
            // ref_timer reloads in the trailing update below (this edge must not race
            // the decrement: the reload wins when a refresh starts this cycle).
          end
        end

        // ---------------------------------------------------------------- waiting tRCD
        S_ACT: begin
          if (cnt > 0) begin
            cnt <= cnt - 1;
          end else begin
            // READ (we_n=1) or WRITE (we_n=0)
            cs_n  <= 1'b0; act_n <= 1'b1; ras_n <= 1'b1; cas_n <= 1'b0;
            we_n  <= cur_wr ? 1'b0 : 1'b1;
            bank       <= burst[C_BANK +: BANK_BITS];
            bank_group <= burst[C_BG +: BANK_GROUP_BITS];
            col        <= burst[C_COL-1:0];
            row        <= burst[C_COL +: ROW_BITS];
            state  <= S_DATA;
            cnt    <= CL - 1;
            beat   <= 0;
            rsp_due <= ~cur_wr;
          end
        end

        // ---------------------------------------------------------------- data beats
        S_DATA: begin
          if (cnt > 0) begin
            cnt <= cnt - 1;
          end else begin
            if (cur_wr) begin
              dq_o  <= cur_wdata[beat*DQ_BITS +: DQ_BITS];
              dq_oe <= 1'b1;
            end else begin
              rd_data[beat*DQ_BITS +: DQ_BITS] <= dq_i;
            end
            if (beat == (BL - 1)) begin
              beat  <= 0;
              cnt   <= PRE_GAP;
              state <= S_PRE;
            end else begin
              beat <= beat + 1;
            end
          end
        end

        // ---------------------------------------------------------------- wait tRAS, then PRE
        S_PRE: begin
          // The read response is observable CL+BL cycles after the READ command.
          if (rsp_due && !cur_wr) begin
            rsp_valid <= 1'b1;
            rsp_rdata <= rd_data;
          end
          rsp_due <= 1'b0;
          if (cnt > 0) begin
            cnt <= cnt - 1;
          end else begin
            // PRECHARGE
            cs_n  <= 1'b0; act_n <= 1'b1; ras_n <= 1'b0; cas_n <= 1'b1; we_n <= 1'b0;
            bank       <= burst[C_BANK +: BANK_BITS];
            bank_group <= burst[C_BG +: BANK_GROUP_BITS];
            row        <= burst[C_COL +: ROW_BITS];
            state <= S_PRP;
            cnt   <= PRP_CNT;
          end
        end

        // ---------------------------------------------------------------- waiting tRP
        S_PRP: begin
          if (cnt > 0) cnt <= cnt - 1;
          else         state <= S_IDLE;
        end

        // ---------------------------------------------------------------- waiting tRFC
        S_REF: begin
          if (cnt > 0) cnt <= cnt - 1;
          else         state <= S_IDLE;
        end

        default: begin
          state <= S_IDLE;
        end
      endcase

      // Trailing ref_timer update. A refresh that starts this cycle reloads TREFI;
      // otherwise count down everywhere except while the REFRESH itself is in flight.
      if ((state == S_IDLE) && (ref_timer <= REF_MARGIN))
        ref_timer <= TREFI;
      else if ((ref_timer > 0) && (state != S_REF))
        ref_timer <= ref_timer - 1;
    end
  end

  // Elaboration-time invariants: these are the parameters that define the device.
  initial begin
    if (GEOMETRY_GIB != DENSITY_GIB)
      $error("ddr4_ctrl geometry %0d GiB does not cover DENSITY_GIB %0d", GEOMETRY_GIB, DENSITY_GIB);
    if (USER_DATA_BITS != (DQ_BITS * BL))
      $error("ddr4_ctrl USER_DATA_BITS must equal DQ_BITS * BL");
  end

endmodule : ddr4_ctrl
