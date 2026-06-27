#include <iostream>
#include <queue>
#include <string>

struct TreeNode {
    int data;
    TreeNode* left;
    TreeNode* right;
    TreeNode(int d) : data(d), left(nullptr), right(nullptr) {}
};

TreeNode* __bst_insert(TreeNode* root, int value) {
    if (!root) return new TreeNode(value);
    if (value < root->data) root->left = __bst_insert(root->left, value);
    else root->right = __bst_insert(root->right, value);
    return root;
}

void __bst_inorder(TreeNode* root) {
    if (!root) return;
    __bst_inorder(root->left);
    std::cout << root->data << " ";
    __bst_inorder(root->right);
}

void __bst_preorder(TreeNode* root) {
    if (!root) return;
    std::cout << root->data << " ";
    __bst_preorder(root->left);
    __bst_preorder(root->right);
}

void __bst_postorder(TreeNode* root) {
    if (!root) return;
    __bst_postorder(root->left);
    __bst_postorder(root->right);
    std::cout << root->data << " ";
}

void __bst_bfs(TreeNode* root) {
    if (!root) return;
    std::queue<TreeNode*> q; q.push(root);
    while (!q.empty()) {
        TreeNode* cur = q.front(); q.pop();
        std::cout << cur->data << " ";
        if (cur->left) q.push(cur->left);
        if (cur->right) q.push(cur->right);
    }
}

class Database {
  public:
    TreeNode* root_node = nullptr;
    Database() {
        std::cout << "Initializing Server Network (BST)..." << std::endl;
        root_node = __bst_insert(root_node, 50);
        root_node = __bst_insert(root_node, 25);
        root_node = __bst_insert(root_node, 75);
        root_node = __bst_insert(root_node, 15);
        root_node = __bst_insert(root_node, 35);
        root_node = __bst_insert(root_node, 60);
        root_node = __bst_insert(root_node, 85);
    }
    void searchFor(int target) {
        std::cout << "--- Searching for Server: " << target << " ---" << std::endl;
        TreeNode* current = nullptr;
        current = root_node;
        bool found = false;
        while (current != nullptr) {
            int val = 0;
            val = current->data;
            if (val == target) {
                std::cout << "SUCCESS: Server " << val << " located in memory!" << std::endl;
                found = true;
                break;
            }
            if (target < val) {
                std::cout << "Target is smaller. Routing LEFT from " << val << std::endl;
                current = current->left;
            } else {
                std::cout << "Target is larger. Routing RIGHT from " << val << std::endl;
                current = current->right;
            }
        }
        if (found == false) {
            std::cout << "FAILED: Server " << target << " does not exist in this network." << std::endl;
        }
    }
};


int main() {
    Database db;
    db.searchFor(35);
    std::cout << "" << std::endl;
    db.searchFor(99);
    return 0;
}
