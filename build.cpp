#include <iostream>
#include <string>
#include <vector>
#include <stack>
#include <queue>
#include <unordered_map>

class BankAccount { 
  public:
    std::string owner = "Unknown";
    int balance = 0;
    void checkBalance() {
    std::cout << "Current Balance is:" << std::endl;
    std::cout << balance << std::endl;
    }
    void deposit(int amount) {
    balance = balance + amount;
    std::cout << "Deposit successful!" << std::endl;
    }
    int withdraw(int amount) {
    if (balance < amount) {
    std::cout << "Error: Insufficient funds!" << std::endl;
    return 0;
    }
    balance = balance - amount;
    std::cout << "Withdrawal successful!" << std::endl;
    return amount;
    }
};

int main() {
    std::cout << "Starting Banking System..." << std::endl;
    BankAccount vishalAccount;
    vishalAccount.owner = "Vishal";
    vishalAccount.balance = 500;
    std::cout << "Account Owner:" << std::endl;
    std::cout << vishalAccount.owner << std::endl;
    vishalAccount.checkBalance();
    std::cout << "Depositing 200..." << std::endl;
    vishalAccount.deposit(200);
    vishalAccount.checkBalance();
    std::cout << "Withdrawing 100..." << std::endl;
    int cash = 0;
    cash = vishalAccount.withdraw(100);
    std::cout << "Money in hand:" << std::endl;
    std::cout << cash << std::endl;
    return 0;
}
