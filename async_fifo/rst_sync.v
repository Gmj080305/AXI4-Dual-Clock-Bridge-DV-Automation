`timescale 1ns / 1ps
//////////////////////////////////////////////////////////////////////////////////
// Reset synchronizer: asserts asynchronously, releases on the second clk edge
// after arst_n goes high.
//////////////////////////////////////////////////////////////////////////////////
module rst_sync(
    input clk,arst_n,
    
    output reg rst_n
    );
    
    reg rst1_n;
    
    always @(posedge clk or negedge arst_n) begin
        if(!arst_n) {rst_n,rst1_n} <=0;
        else {rst_n,rst1_n} <={rst1_n,1'b1};
    end
endmodule
