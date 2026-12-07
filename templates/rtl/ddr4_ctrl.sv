// =============================================================================
// ddr4_ctrl — starting point for the agent loop (16 GiB DDR4-3200, CL22).
//
// This is deliberately a first attempt: it elaborates, it talks to the golden
// testbench, and it does not pass. The loop must make it pass without touching
// tb/, goals/ or GOAL.md.
// =============================================================================
module ddr4_ctrl #(
    parameter int unsigned DENSITY_GIB     = 16,
    parameter int unsigned ADDR_BITS       = 34,
    parameter int unsigned ROW_BITS        = 14,
    parameter int unsigned COL_BITS        = 10,
    parameter int unsigned BANK_BITS       = 2,
    parameter int unsigned BANK_GROUP_BITS = 2,
    parameter int unsigned DQ_BITS         = 64,
    parameter int unsigned USER_DATA_BITS  = 512,
    parameter int unsigned BL              = 8,
    parameter int unsigned CL              = 22,
    parameter int unsigned RCD             = 22,
    parameter int unsigned RP              = 22,
    parameter int unsigned RAS_MIN         = 53,
    parameter int unsigned RC              = 75,
    parameter int unsigned RFC             = 368,
    parameter int unsigned TREFI           = 6240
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

  localparam int unsigned BURST_BYTES  = (DQ_BITS / 8) * BL;
  localparam int unsigned ROW_BYTES    = BURST_BYTES * (1 << COL_BITS);
  localparam int unsigned BANK_BYTES   = ROW_BYTES * (1 << ROW_BITS);
  localparam int unsigned GEOMETRY_GIB = (BANK_BYTES / (1024 * 1024 * 1024)) * BANKS;

  // Field offsets measured from the bottom of a column index.
  localparam int unsigned C_COL  = COL_BITS;
  localparam int unsigned C_BANK = COL_BITS + ROW_BITS;
  localparam int unsigned C_BG   = COL_BITS + ROW_BITS + BANK_BITS;

  localparam int unsigned PRE_GAP  = (RAS_MIN > (RCD + CL + BL)) ? (RAS_MIN - (RCD + CL + BL)) : 0;
  localparam int unsigned REOPEN_GAP = (RC > (RAS_MIN + RP)) ? (RC - (RAS_MIN + RP)) : 0;
  localparam int unsigned PRP_CNT    = RP - 1 + REOPEN_GAP;

  typedef enum logic [2:0] {
      S_IDLE,
      S_ACT,
      S_DATA,
      S_PRE,
      S_PRP,
      S_REF
  } state_e;

  state_e                     state;
  int unsigned                cnt;
  int unsigned                beat;
  logic                       rsp_due;
  logic                       cur_wr;
  logic [ADDR_BITS-7:0]       burst;
  logic [USER_DATA_BITS-1:0]  cur_wdata;
  logic [USER_DATA_BITS-1:0]  rd_data;
  int unsigned                ref_timer;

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
      cs_n  <= 1'b1; act_n <= 1'b1; ras_n <= 1'b1; cas_n <= 1'b1; we_n <= 1'b1;
      dq_oe     <= 1'b0;
      req_ready <= 1'b0;
      rsp_valid <= 1'b0;

      case (state)
        S_IDLE: begin
          if (req_valid && aligned && (ref_timer != 0)) begin
            cur_wr    <= req_write;
            burst     <= req_addr[ADDR_BITS-1:6];
            cur_wdata <= req_wdata;
            req_ready <= 1'b1;
            cs_n  <= 1'b0; act_n <= 1'b0; ras_n <= 1'b0; cas_n <= 1'b1; we_n <= 1'b1;
            bank       <= req_addr[C_BANK +: BANK_BITS];
            bank_group <= req_addr[C_BG +: BANK_GROUP_BITS];
            row        <= req_addr[C_COL +: ROW_BITS];
            state  <= S_ACT;
            cnt    <= RCD - 1;
            beat   <= 0;
          end else if (ref_timer == 0) begin
            cs_n  <= 1'b0; act_n <= 1'b0; ras_n <= 1'b0; cas_n <= 1'b0; we_n <= 1'b1;
            state     <= S_REF;
            cnt       <= RFC - 1;
            ref_timer <= TREFI;
          end
        end

        S_ACT: begin
          if (cnt > 0) begin
            cnt <= cnt - 1;
          end else begin
            cs_n  <= 1'b0; act_n <= 1'b1; ras_n <= 1'b1; cas_n <= 1'b0;
            we_n  <= cur_wr ? 1'b0 : 1'b1;
            bank       <= burst[C_BANK +: BANK_BITS];
            bank_group <= burst[C_BG +: BANK_GROUP_BITS];
            col        <= burst[C_COL-1:0];
            row        <= burst[C_COL +: ROW_BITS];
            state  <= S_DATA;
            cnt    <= CL - 3;
            beat   <= 0;
            rsp_due <= ~cur_wr;
          end
        end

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

        S_PRE: begin
          if (rsp_due && !cur_wr) begin
            rsp_valid <= 1'b1;
            rsp_rdata <= rd_data;
          end
          rsp_due <= 1'b0;
          if (cnt > 0) begin
            cnt <= cnt - 1;
          end else begin
            bank       <= burst[C_BANK +: BANK_BITS];
            bank_group <= burst[C_BG +: BANK_GROUP_BITS];
            row        <= burst[C_COL +: ROW_BITS];
            state <= S_PRP;
            cnt   <= PRP_CNT;
          end
        end

        S_PRP: begin
          if (cnt > 0) cnt <= cnt - 1;
          else         state <= S_IDLE;
        end

        S_REF: begin
          if (cnt > 0) cnt <= cnt - 1;
          else         state <= S_IDLE;
        end

        default: begin
          state <= S_IDLE;
        end
      endcase

      if ((ref_timer > 0) && (state != S_REF)) ref_timer <= ref_timer - 1;
    end
  end

  initial begin
    assert (GEOMETRY_GIB == DENSITY_GIB)
        else $error("ddr4_ctrl geometry %0d GiB does not cover DENSITY_GIB %0d", GEOMETRY_GIB, DENSITY_GIB);
    assert (USER_DATA_BITS == (DQ_BITS * BL))
        else $error("ddr4_ctrl USER_DATA_BITS must equal DQ_BITS * BL");
  end

endmodule : ddr4_ctrl
